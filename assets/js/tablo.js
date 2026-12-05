/*
 * The blind timer display (табло).
 *
 * - Counts seconds in the browser with window.BlindClock and resyncs with the server every
 *   data-sync-seconds. The server's clock wins: each sync measures the offset between the
 *   device and the server (the server's "now" against the middle of the request), and the
 *   display counts on a monotonic clock (performance.now) shifted by it.
 * - One sync at a time (a tick is skipped while one is out; a request gives up after
 *   SYNC_TIMEOUT_MS). A failed sync keeps the local clock running, through the levels it already
 *   has. The small "нет связи" mark shows after OFFLINE_FAILURES failures in a row or once no sync
 *   has succeeded for offlineMs (a few intervals), and goes away with the next success: one lost
 *   request at a 1 s interval does not make it flicker.
 * - Organizer controls (only when data-act-url is set): buttons and the space bar. Every press
 *   has its own idempotency key; a press that got no answer is sent again with the same key.
 * - Sound only after the first tap (browsers block it until a gesture): a short beep a minute
 *   before a level ends, and at the level change (or when the last level runs out) the level
 *   sound: the theme's level_sound file when it names one, played once to its end and never
 *   stopped by an overlay, else gong(), synthesized with Web Audio (no file); the gong also
 *   plays when that file fails or is not ready within LEVEL_SOUND_WAIT_MS. Nothing plays while
 *   paused (a pause cancels a level sound still loading), nor on the preview's scene switches
 *   (its "Смена уровня" button plays the level sound). The Screen Wake Lock where supported.
 * - The last minute of a level (BlindClock lastMinute, live.clock.Clock.last_minute) puts
 *   tablo-last-minute on <body>: the board turns red. The progress bars (the board's and the
 *   break screen's) are set in the same frame from the same clock, and so is each bar's rider
 *   (live/_progress_rider.html: --progress on its track puts the rider's front at the fill
 *   edge). tablo-is-running on <body> while the clock runs lets the rider bob (CSS, not under
 *   reduced motion). The rider is the club's tractor, or the theme's progress_icon once it loads;
 *   an icon that fails to load brings the tractor back.
 * - Theme nights (live.themes): each sync passes the last action seen (data-event-cursor, the
 *   latest one when the page was rendered, so nothing is replayed) and gets the table events
 *   since and the theme. Events play one after another in the overlay, each for its seconds; a
 *   winner with 0 seconds stays, until a sync shows more than one player in again (an undo) or
 *   the game ends (the display stops, the winner stays). A theme sound plays only once sound is
 *   on; without it the overlay still shows. An event's sound lasts as long as its overlay: it
 *   fades out (FADE_SECONDS) when the overlay ends or the next event replaces it; a winner that
 *   stays plays its file once, to the end. During a break with the theme's break event on, the
 *   break screen rotates the theme's tips, and the break sound loops while the clock runs on that
 *   break row; it fades out when the break ends, the clock is paused, the row changes, the theme
 *   turns the break off or the display stops, and starts again on resume.
 * - The theme preview (data-preview): no cursor; the buttons play the server's sample events.
 */
(() => {
  "use strict";

  const body = document.body;
  const clockApi = window.BlindClock;
  const find = (name) => document.querySelector(`[data-${name}]`);
  const WARN_AT = 60 * 1000;
  const SYNC_MS = Number(body.dataset.syncSeconds || 5) * 1000;
  const SYNC_TIMEOUT_MS = 4000;
  const OFFLINE_FAILURES = 3;
  const offlineMs = Math.max(5000, 3 * SYNC_MS);
  const FADE_SECONDS = 0.3;

  let state = null;
  let offset = 0; // server epoch ms minus local epoch ms
  let rendered = null; // what the last frame showed, to spot changes
  let busy = false;

  const preview = "preview" in body.dataset;
  const TIP_MS = Number(body.dataset.tipSeconds || 12) * 1000;
  let cursor = body.dataset.eventCursor || "0";
  let theme = null;
  let samples = {};
  let scene = ""; // preview only: "break" shows the sample break
  const queue = [];
  let showing = null; // { event, persistent, timer }
  let eventSound = null; // the sound of the event on screen (a handle from startSound)
  let breakSound = null; // { key, handle }: the break music playing, key = row and file
  let breakScreen = false;
  let tipIndex = 0;
  let tipShownAt = 0;

  const localNow = () => performance.timeOrigin + performance.now();
  const serverNow = () => localNow() + offset;

  function show(name, visible) {
    const element = find(name);
    if (element) {
      element.hidden = !visible;
    }
  }

  function text(name, value) {
    const element = find(name);
    if (element && element.textContent !== value) {
      element.textContent = value;
    }
  }

  const blinds = (row) => `${clockApi.money(row.small)} / ${clockApi.money(row.big)}`;

  // Drawing one frame.

  function render() {
    connection();
    if (!state) {
      return;
    }
    const now = serverNow();
    const clock = clockApi.clockAt(state.levels, state.position, state.started, state.paused, now);
    const row = clock.current;

    text("clock", clockApi.format(clock.remaining));
    progressBar("progress", clock);
    body.classList.toggle("tablo-is-paused", clock.paused);
    body.classList.toggle("tablo-is-break", row.isBreak);
    body.classList.toggle("tablo-last-minute", clock.lastMinute);
    body.classList.toggle("tablo-is-running", !clock.paused && !clock.finished);
    show("paused-stamp", clock.paused);
    show("finished", clock.finished);

    text(
      "level-line",
      row.isBreak
        ? `${row.label} · ${row.minutes} мин`
        : `Уровень ${row.number} · из ${clock.levelCount} · ${row.minutes} мин`,
    );
    show("blinds", !row.isBreak);
    show("break", row.isBreak);
    const next = clock.nextLevel;
    if (row.isBreak) {
      text("break-label", row.label);
      text("break-clock", clockApi.format(clock.remaining));
      show("break-next", Boolean(next));
      text("break-next-value", next ? blinds(next) : "");
    } else {
      text("blinds-now", blinds(row));
      show("next", Boolean(next));
      text("blinds-next", next ? blinds(next) : "");
    }

    // Right column. No break left: no "до перерыва" at all.
    const pause = clock.nextBreak;
    show("until-break-block", Boolean(pause));
    if (pause) {
      text("until-break", clockApi.format(clock.untilBreak));
      const before = clock.levelBefore(pause);
      const parts = [];
      if (before) {
        parts.push(`после ${before.number}-го уровня`);
      }
      if (pause.addon) {
        parts.push("аддон");
      }
      text("until-break-note", parts.join(" · "));
    }
    const open = state.stage === "rebuys";
    text("rebuys", open ? "Открыты" : "Закрыты");
    text(
      "rebuys-note",
      open && clock.rebuysUntil ? `до конца ${clock.rebuysUntil.number}-го уровня` : "",
    );
    text("players", `${state.players} / ${state.total}`);
    text("bank", clockApi.money(state.bank));
    const toggle = document.querySelector('[data-act="toggle"]');
    if (toggle) {
      toggle.textContent = clock.paused ? "Продолжить" : "Пауза";
    }

    sounds(clock);
    breakFrame(clock);
    breakMusic(clock);
    rendered = { position: row.position, remaining: clock.remaining, finished: clock.finished };
  }

  // A row's progress: elapsed seconds with fractions, from the frame's clock (no timer of its own).
  function progressBar(name, clock) {
    const bar = find(name);
    if (!bar) {
      return;
    }
    const duration = clock.current.duration / 1000;
    bar.max = duration;
    bar.value = Math.min(Math.max(duration - clock.remaining / 1000, 0), duration);
    ride(bar);
  }

  // The rider's front at the bar's fill edge: --progress (0 to 1) on the bar's track.
  function ride(bar) {
    const track = bar.closest("[data-progress-track]");
    if (!track) {
      return;
    }
    const ratio = bar.max > 0 ? Math.min(Math.max(bar.value / bar.max, 0), 1) : 0;
    track.style.setProperty("--progress", String(ratio));
  }

  // Theme nights.

  const overlay = find("overlay");
  const config = (kind) => theme?.events?.[kind] || null;

  // "{name} · {place} место" with the values; "{{" and "}}" are the braces themselves.
  function substitute(template, event) {
    const values = {
      name: event.name ?? "",
      place: event.place == null ? "" : String(event.place),
      amount: event.amount == null ? "" : clockApi.money(event.amount),
      count: event.count == null ? "" : String(event.count),
    };
    return (template || "").replace(/\{\{|\}\}|\{(\w+)\}/g, (match, key) => {
      if (match === "{{") {
        return "{";
      }
      if (match === "}}") {
        return "}";
      }
      return values[key] ?? "";
    });
  }

  // Text into an element, its figures in PT Mono (as the |figures filter does on the site).
  function figures(name, value) {
    const element = find(name);
    if (!element) {
      return;
    }
    const parts = value.split(/(\d(?:[\d\u00a0]*\d)?)/).filter(Boolean);
    element.replaceChildren(
      ...parts.map((part) => {
        if (!/^\d/.test(part)) {
          return document.createTextNode(part);
        }
        const span = document.createElement("span");
        span.className = "tablo-overlay-num";
        span.textContent = part;
        return span;
      }),
    );
    element.hidden = value === "";
  }

  function setStyle(style) {
    for (const name of [...body.classList]) {
      if (name.startsWith("tablo-overlay-")) {
        body.classList.remove(name);
      }
    }
    body.classList.toggle("tablo-has-overlay", Boolean(style));
    if (style) {
      body.classList.add(`tablo-overlay-${style}`);
    }
  }

  function hideOverlay() {
    if (showing) {
      clearTimeout(showing.timer);
    }
    stopSound(eventSound);
    eventSound = null;
    showing = null;
    overlay.hidden = true;
    overlay.classList.remove("is-entering");
    setStyle("");
  }

  function showEvent(event) {
    const shown = config(event.kind);
    if (!shown) {
      return;
    }
    figures("overlay-title", substitute(shown.title, event));
    figures("overlay-caption", substitute(shown.caption, event));
    figures("overlay-note", event.note || "");
    setStyle(shown.style);
    overlay.hidden = false;
    overlay.classList.remove("is-entering");
    void overlay.offsetWidth; // restart the entrance
    overlay.classList.add("is-entering");
    eventSound = startSound(shown.sound);
    const persistent = event.kind === "winner" && !shown.seconds;
    showing = { event, persistent, timer: null };
    if (!persistent) {
      showing.timer = setTimeout(() => {
        hideOverlay();
        playNext();
      }, Math.max(shown.seconds, 1) * 1000);
    }
  }

  // The next queued event, unless one is on screen; a winner that stays makes way for it.
  function playNext() {
    if (showing && !showing.persistent) {
      return;
    }
    const event = queue.shift();
    if (!event) {
      return;
    }
    hideOverlay();
    showEvent(event);
  }

  function enqueue(events) {
    for (const event of events) {
      if (config(event.kind)?.enabled) {
        queue.push(event);
      }
    }
    playNext();
  }

  // Sounds: fetched once per URL (same origin: connect-src 'self'), decoded on first play. A
  // fetch or decode that fails marks its entry failed: the preload (setTheme, on every sync)
  // leaves it alone, so a broken URL is not fetched every second, and the next play evicts it
  // and fetches again.
  const soundCache = new Map();

  function loadSound(url, retry = false) {
    if (!url) {
      return;
    }
    const cached = soundCache.get(url);
    if (cached && !(retry && cached.failed)) {
      return;
    }
    const entry = { bytes: null, decoded: null, failed: false };
    entry.bytes = fetch(url, { credentials: "same-origin" })
      .then((response) => (response.ok ? response.arrayBuffer() : null))
      .catch(() => null)
      .then((bytes) => {
        entry.failed = !bytes;
        return bytes;
      });
    soundCache.set(url, entry);
  }

  // How long a level change waits for the theme's level sound before the gong plays instead.
  const LEVEL_SOUND_WAIT_MS = 1500;

  // Starts a sound (looped or once) and returns its handle for stopSound, or null without
  // sound. The file may still be loading: a handle stopped before it is ready never plays.
  // With a fallback (the level sound's gong), a file that fails, or is not ready within
  // LEVEL_SOUND_WAIT_MS, plays the fallback instead, unless the handle was stopped first.
  function startSound(url, { loop = false, fallback = null } = {}) {
    if (!url || !audio || audio.state !== "running") {
      return null;
    }
    const handle = { source: null, gain: null, stopped: false, timer: null };
    loadSound(url, true);
    const entry = soundCache.get(url);
    const failed = () => {
      clearTimeout(handle.timer);
      if (fallback && !handle.stopped) {
        handle.stopped = true;
        fallback();
      }
    };
    if (fallback) {
      handle.timer = setTimeout(failed, LEVEL_SOUND_WAIT_MS);
    }
    (async () => {
      try {
        const bytes = await entry.bytes;
        if (!bytes) {
          failed();
          return;
        }
        if (!entry.decoded) {
          entry.decoded = await audio.decodeAudioData(bytes.slice(0));
        }
        clearTimeout(handle.timer);
        if (handle.stopped) {
          return;
        }
        handle.gain = audio.createGain();
        handle.source = audio.createBufferSource();
        handle.source.buffer = entry.decoded;
        handle.source.loop = loop;
        handle.source.connect(handle.gain).connect(audio.destination);
        handle.source.start();
      } catch {
        // A file the browser cannot play: the overlay is enough (the level change: the gong).
        entry.failed = true;
        failed();
      }
    })();
    return handle;
  }

  // Fades a sound out and stops it; a sound that already ended or never started is fine.
  function stopSound(handle) {
    if (!handle || handle.stopped) {
      return;
    }
    handle.stopped = true;
    clearTimeout(handle.timer);
    if (!handle.source) {
      return;
    }
    const now = audio.currentTime;
    const level = handle.gain.gain;
    level.cancelScheduledValues(now);
    level.setValueAtTime(level.value, now);
    level.linearRampToValueAtTime(0, now + FADE_SECONDS);
    try {
      handle.source.stop(now + FADE_SECONDS);
    } catch {
      // Stopped already.
    }
  }

  // The break music: what should play now (the break row and its file), compared every frame.
  function breakMusic(clock) {
    const shown = config("break");
    const row = clock.current;
    const wanted =
      breakScreen && !clock.paused && !clock.finished && shown?.sound
        ? `${row.position}|${shown.sound}`
        : "";
    if ((breakSound?.key || "") === wanted) {
      return;
    }
    stopBreakMusic();
    const handle = wanted ? startSound(shown.sound, { loop: true }) : null;
    if (handle) {
      breakSound = { key: wanted, handle }; // without sound yet: tried again next frame
    }
  }

  function stopBreakMusic() {
    stopSound(breakSound?.handle);
    breakSound = null;
  }

  function setTheme(next) {
    theme = next;
    for (const shown of Object.values(theme.events || {})) {
      loadSound(shown.sound);
    }
    loadSound(theme.level_sound);
    breakArt();
    progressIcon();
  }

  // The theme's progress icon rides the bars instead of the tractor, but only once it has loaded:
  // until its "load" the tractor stays. Its URL is its hash, so a failed one stays failed
  // (iconFailed) until the theme names another; the tractor shows meanwhile. Every sync calls
  // this with the same URL: nothing is written then (no new request, no flicker).
  let iconFailed = "";

  function progressIcon() {
    const url = theme?.progress_icon || "";
    for (const icon of document.querySelectorAll("[data-progress-icon]")) {
      if (url && icon.getAttribute("src") !== url) {
        icon.src = url;
      } else if (!url && icon.hasAttribute("src")) {
        icon.removeAttribute("src");
      }
      const own =
        Boolean(url) &&
        iconFailed !== url &&
        icon.getAttribute("src") === url &&
        icon.complete &&
        icon.naturalWidth > 0;
      if (icon.hidden === own) {
        icon.hidden = !own;
      }
      const tractor = icon.parentElement.querySelector("[data-progress-tractor]");
      if (tractor && tractor.hasAttribute("hidden") !== own) {
        tractor.toggleAttribute("hidden", own); // an SVG element has no hidden property
      }
    }
  }

  function watchIcons() {
    for (const icon of document.querySelectorAll("[data-progress-icon]")) {
      icon.addEventListener("load", progressIcon);
      icon.addEventListener("error", () => {
        const url = icon.getAttribute("src") || "";
        if (!url) {
          return;
        }
        iconFailed = url;
        progressIcon();
      });
    }
  }

  // The theme's accent and cover on the break screen. The cover is loaded as soon as the theme
  // names it (its URL is its hash, cached for good), so it is ready when the break starts;
  // without a cover, or if it fails to load, the break screen keeps its plain layout.
  let coverFailed = "";

  function breakArt() {
    const screen = find("break-screen");
    const cover = find("break-cover");
    if (theme.accent) {
      screen.style.setProperty("--theme-accent", theme.accent);
    } else {
      screen.style.removeProperty("--theme-accent");
    }
    const url = theme.cover || "";
    if (url && cover.getAttribute("src") !== url) {
      cover.src = url;
    } else if (!url && cover.hasAttribute("src")) {
      cover.removeAttribute("src");
    }
    const split = Boolean(url) && coverFailed !== url;
    cover.hidden = !split;
    screen.classList.toggle("tablo-break-screen-split", split);
  }

  function watchCover() {
    const cover = find("break-cover");
    cover?.addEventListener("error", () => {
      coverFailed = cover.getAttribute("src") || "";
      if (theme) {
        breakArt();
      }
    });
  }

  function showTip(tips) {
    const box = find("tip-box");
    box.hidden = tips.length === 0;
    if (!tips.length) {
      return;
    }
    tipIndex %= tips.length;
    text("tip", tips[tipIndex]);
    text("tip-count", `${tipIndex + 1} / ${tips.length}`);
    tipShownAt = localNow();
    const screen = find("break-screen");
    screen.classList.remove("is-entering");
    void screen.offsetWidth;
    screen.classList.add("is-entering");
  }

  function breakFrame(clock) {
    const shown = config("break");
    const row = clock.current;
    const on = Boolean(row.isBreak && shown?.enabled);
    const tips = theme?.tips || [];
    if (on !== breakScreen) {
      breakScreen = on;
      show("break-screen", on);
      body.classList.toggle("tablo-has-break-screen", on);
      if (on) {
        tipIndex = 0;
        showTip(tips);
      }
    }
    if (!on) {
      return;
    }
    text("break-screen-theme", theme.name || "");
    text("break-screen-title", substitute(shown.title, {}) || row.label);
    text("break-screen-clock", clockApi.format(clock.remaining));
    progressBar("break-screen-progress", clock);
    show("break-screen-addon", Boolean(row.addon));
    const next = clock.nextLevel;
    text("break-screen-next-label", next ? `Дальше: уровень ${next.number} · ` : "");
    text("break-screen-next-blinds", next ? blinds(next) : "");
    if (tips.length && localNow() - tipShownAt >= TIP_MS) {
      tipIndex += 1;
      showTip(tips);
    }
  }

  // Sound.

  let audio = null;

  function unlockSound() {
    if (!audio) {
      const Context = window.AudioContext || window.webkitAudioContext;
      audio = Context ? new Context() : null;
    }
    if (audio && audio.state === "suspended") {
      audio.resume();
    }
    show("sound-prompt", false);
  }

  function beep(times) {
    if (!audio || audio.state !== "running") {
      return;
    }
    for (let i = 0; i < times; i += 1) {
      const start = audio.currentTime + i * 0.25;
      const tone = audio.createOscillator();
      const gain = audio.createGain();
      tone.frequency.value = 880;
      gain.gain.setValueAtTime(0.0001, start);
      gain.gain.exponentialRampToValueAtTime(0.4, start + 0.01);
      gain.gain.exponentialRampToValueAtTime(0.0001, start + 0.18);
      tone.connect(gain).connect(audio.destination);
      tone.start(start);
      tone.stop(start + 0.2);
    }
  }

  // The level change gong: seven inharmonic partials (some in slightly detuned pairs, which
  // beat), each decaying on its own (2.4 s low to 0.35 s high), struck by a 30 ms band-passed
  // noise burst, through a compressor. About 2.5 s, loudest in the 300-1500 Hz band that music
  // masks least. [frequency Hz, decay s, level]
  const GONG_PARTIALS = [
    [165, 2.4, 0.25],
    [166.4, 2.4, 0.15],
    [247, 2.0, 0.22],
    [248.6, 2.0, 0.12],
    [331, 1.7, 0.3],
    [457, 1.3, 0.3],
    [459.3, 1.3, 0.18],
    [610, 1.0, 0.28],
    [880, 0.6, 0.2],
    [1320, 0.35, 0.12],
  ];
  const STRIKE_SECONDS = 0.03;
  let noise = null; // the strike's noise, made once

  function gong() {
    if (!audio || audio.state !== "running") {
      return;
    }
    const start = audio.currentTime + 0.01;
    const compressor = audio.createDynamicsCompressor();
    compressor.threshold.value = -18;
    compressor.ratio.value = 6;
    const master = audio.createGain();
    master.gain.value = 0.9;
    compressor.connect(master).connect(audio.destination);
    for (const [frequency, decay, level] of GONG_PARTIALS) {
      const tone = audio.createOscillator();
      const gain = audio.createGain();
      tone.frequency.value = frequency;
      gain.gain.setValueAtTime(0.0001, start);
      gain.gain.exponentialRampToValueAtTime(level, start + 0.005);
      gain.gain.exponentialRampToValueAtTime(0.0001, start + decay);
      tone.connect(gain).connect(compressor);
      tone.start(start);
      tone.stop(start + decay + 0.05);
    }
    if (!noise) {
      const length = Math.round(audio.sampleRate * STRIKE_SECONDS);
      noise = audio.createBuffer(1, length, audio.sampleRate);
      const samples = noise.getChannelData(0);
      for (let i = 0; i < length; i += 1) {
        samples[i] = Math.random() * 2 - 1;
      }
    }
    const strike = audio.createBufferSource();
    strike.buffer = noise;
    const band = audio.createBiquadFilter();
    band.type = "bandpass";
    band.frequency.value = 1200;
    band.Q.value = 1.2;
    const level = audio.createGain();
    level.gain.setValueAtTime(0.5, start);
    level.gain.exponentialRampToValueAtTime(0.0001, start + STRIKE_SECONDS);
    strike.connect(band).connect(level).connect(compressor);
    strike.start(start);
  }

  // The theme's level sound (a URL, once to its end) or the built-in gong, also when the file
  // fails or is not ready in time. Its handle is kept: a pause cancels it (sounds()).
  let levelHandle = null;

  function levelSound() {
    stopSound(levelHandle);
    const url = theme?.level_sound || null;
    levelHandle = url ? startSound(url, { fallback: gong }) : null;
    if (!url) {
      gong();
    }
  }

  // The preview's scene switches move its sample board: there only the buttons make sound. A
  // pause cancels the level sound, so one still loading never starts on a paused clock.
  function sounds(clock) {
    if (!rendered || preview) {
      return;
    }
    if (clock.paused) {
      stopSound(levelHandle);
      levelHandle = null;
      return;
    }
    const changed = clock.current.position !== rendered.position;
    if (changed || (clock.finished && !rendered.finished)) {
      levelSound();
    } else if (rendered.remaining > WARN_AT && clock.remaining <= WARN_AT) {
      beep(1);
    }
  }

  // Server state.

  function apply(data, sentAt, receivedAt) {
    offset = data.now - (sentAt + receivedAt) / 2;
    state = data;
    if (data.theme) {
      setTheme(data.theme);
    }
    if (data.samples) {
      samples = data.samples;
    }
    if (data.cursor !== undefined) {
      cursor = String(data.cursor);
    }
    // An undone last bust: the game goes on, so the winner leaves the screen.
    if (showing?.persistent && data.players > 1) {
      hideOverlay();
    }
    if (data.events) {
      enqueue(data.events);
    }
    render();
  }

  function stop(message) {
    state = null;
    queue.length = 0;
    if (!showing?.persistent) {
      hideOverlay(); // the winner stays on a finished game
    }
    stopBreakMusic();
    body.classList.remove("tablo-last-minute");
    body.classList.remove("tablo-is-running");
    text("level-line", message);
    text("clock", "--:--");
    answered();
  }

  // The connection mark: off on any answer, on after several failures or a long silence.
  let failures = 0;
  let lastAnswer = localNow();

  function answered() {
    failures = 0;
    lastAnswer = localNow();
    show("offline", false);
  }

  function failed() {
    failures += 1;
    connection();
  }

  function connection() {
    if (failures >= OFFLINE_FAILURES || localNow() - lastAnswer >= offlineMs) {
      show("offline", true);
    }
  }

  let syncing = false;
  let syncAgain = false; // a sync asked for while one was out (the preview's scene buttons)

  async function sync(force = false) {
    if (syncing) {
      syncAgain = syncAgain || force;
      return;
    }
    syncing = true;
    const sentAt = localNow();
    const abort = new AbortController();
    const timeout = setTimeout(() => abort.abort(), SYNC_TIMEOUT_MS);
    try {
      const url = new URL(body.dataset.stateUrl, window.location.href);
      if (!preview) {
        url.searchParams.set("after", cursor);
      } else if (scene) {
        url.searchParams.set("scene", scene);
      }
      const response = await fetch(url, {
        cache: "no-store",
        credentials: "same-origin",
        headers: { Accept: "application/json" },
        signal: abort.signal,
      });
      if (response.status === 404) {
        stop("Табло отключено: турнир завершён или ссылка заменена.");
        return;
      }
      if (!response.ok || !response.headers.get("Content-Type")?.includes("json")) {
        throw new Error(`HTTP ${response.status}`);
      }
      const data = await response.json();
      apply(data, sentAt, localNow());
      answered();
    } catch {
      failed();
    } finally {
      clearTimeout(timeout);
      syncing = false;
      if (syncAgain) {
        syncAgain = false;
        sync();
      }
    }
  }

  // Organizer controls.

  function newKey() {
    if (crypto.randomUUID) {
      return crypto.randomUUID();
    }
    const bytes = crypto.getRandomValues(new Uint8Array(16));
    bytes[6] = (bytes[6] & 0x0f) | 0x40;
    bytes[8] = (bytes[8] & 0x3f) | 0x80;
    const hex = [...bytes].map((byte) => byte.toString(16).padStart(2, "0")).join("");
    return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
  }

  async function press(name) {
    if (!state || busy) {
      return;
    }
    busy = true;
    const now = serverNow();
    const clock = clockApi.clockAt(state.levels, state.position, state.started, state.paused, now);
    const action = name === "toggle" ? (clock.paused ? "timer-run" : "timer-pause") : name;
    const form = new FormData();
    form.append("key", newKey()); // the same key on every retry of this press
    form.append("from", clock.current.position);
    const url = body.dataset.actUrl.replace("/NAME/", `/${action}/`);
    text("message", "");
    try {
      for (let attempt = 0; attempt < 3; attempt += 1) {
        const sentAt = localNow();
        try {
          const response = await fetch(url, {
            method: "POST",
            body: form,
            credentials: "same-origin",
            headers: { "X-CSRFToken": body.dataset.csrf, Accept: "application/json" },
          });
          if (!response.ok) {
            text("message", `Не записано (ошибка ${response.status}).`);
            return;
          }
          const data = await response.json();
          apply(data, sentAt, localNow());
          answered();
          if (data.error) {
            text("message", data.error);
          }
          return;
        } catch {
          failed();
          await new Promise((resolve) => setTimeout(resolve, 1000));
        }
      }
      text("message", "Нет связи: действие не записано.");
    } finally {
      busy = false;
    }
  }

  // The theme preview's buttons.
  function previewEvent(kind) {
    const note = (message) => text("preview-note", message);
    if (kind === "level") {
      note("");
      if (audio && audio.state === "suspended") {
        audio.resume().then(levelSound); // the first tap may be this one
      } else {
        levelSound();
      }
      return;
    }
    if (kind === "break") {
      scene = scene === "break" ? "" : "break";
      if (scene && !config("break")?.enabled) {
        note("Перерыв в этой тематике выключен: табло покажет обычный перерыв.");
      } else {
        note("");
      }
      sync(true);
      return;
    }
    if (scene) {
      scene = "";
      sync(true);
    }
    const sample = samples[kind];
    if (!sample) {
      return;
    }
    note(config(kind)?.enabled ? "" : "Это событие в тематике выключено: на табло его не будет.");
    queue.length = 0;
    hideOverlay();
    enqueue([sample]);
  }

  document.addEventListener("click", (event) => {
    unlockSound();
    const button = event.target.closest("[data-act]");
    if (button) {
      button.blur(); // the space bar must not press it again
      press(button.dataset.act);
    }
    const sample = event.target.closest("[data-preview-kind]");
    if (sample) {
      previewEvent(sample.dataset.previewKind);
    }
  });

  document.addEventListener("keydown", (event) => {
    unlockSound();
    if (event.code !== "Space" || !body.dataset.actUrl) {
      return;
    }
    event.preventDefault();
    if (!event.repeat) {
      press("toggle");
    }
  });

  // Keep the screen on.

  let lock = null;

  async function keepAwake() {
    if (!("wakeLock" in navigator) || document.visibilityState !== "visible" || lock) {
      return;
    }
    try {
      lock = await navigator.wakeLock.request("screen");
      lock.addEventListener("release", () => {
        lock = null;
      });
    } catch {
      lock = null; // not allowed right now (battery saver, hidden tab)
    }
  }

  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible") {
      keepAwake();
      sync();
    }
  });

  watchCover();
  watchIcons();
  for (const bar of document.querySelectorAll("[data-progress-track] progress")) {
    ride(bar); // the first frame, as the server rendered the bars
  }
  keepAwake();
  sync();
  setInterval(render, 250);
  setInterval(sync, SYNC_MS);
})();
