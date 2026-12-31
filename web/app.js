(() => {
  "use strict";

  const AUDIO_CACHE = "bandle-audio-v10";
  const PREFETCH_CACHE = "bandle-prefetch-v1";
  const PREFETCH_AHEAD = 10;
  const STORAGE_KEY = "bandle-fr-state-v1";
  const DATA_BASE = "/data/";
  const LIVE_API = "/api/state";

  // Instrument SVGs generated via Nano Banana -> /icons/<key>.svg
  const INST_KEYS = new Set(["drums", "bass", "guitar", "piano", "keys_guitar", "other", "vocals"]);

  // Unified Lucide line icon set for UI controls (18px, 1.5 stroke, currentColor)
  const ICON_PATHS = {
    lock: '<rect width="18" height="11" x="3" y="11" rx="2" ry="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/>',
    plus: '<line x1="12" x2="12" y1="5" y2="19"/><line x1="5" x2="19" y1="12" y2="12"/>',
    play: '<polygon points="6 3 20 12 6 21 6 3"/>',
    pause: '<rect x="6" y="4" width="4" height="16" rx="1"/><rect x="14" y="4" width="4" height="16" rx="1"/>',
    x: '<path d="M18 6 6 18"/><path d="m6 6 12 12"/>',
    check: '<path d="M20 6 9 17l-5-5"/>',
  };

  function iconSvg(name) {
    if (INST_KEYS.has(name)) {
      return `<span class="inst-ico" style="--ico-url:url('/icons/${name}.svg')" aria-hidden="true"></span>`;
    }
    const inner = ICON_PATHS[name];
    if (inner) return `<svg class="ico" viewBox="0 0 24 24" aria-hidden="true">${inner}</svg>`;
    return `<span class="inst-ico" style="--ico-url:url('/icons/other.svg')" aria-hidden="true"></span>`;
  }

  const defaultPrefs = {
    seamless: true,
    offlineOnly: false,
    showGuessBar: true,
    showYear: true,
    showPopularity: true,
    showArtistRank: true,
    showSnep: true,
    artists: [],
    decades: [],
    popularities: [],
    minSteps: 0,
    playedIds: [],
    players: [],
  };

  const POPULARITY_TIERS = [
    { key: "culte", label: "Culte" },
    { key: "hit", label: "Très connu" },
    { key: "connu", label: "Moins connu" },
    { key: "pepite", label: "Rare" },
  ];

  const POPULARITY_LABELS = Object.fromEntries(POPULARITY_TIERS.map((x) => [x.key, x.label]));

  const ARTIST_RANK_LABELS = {
    top1: "N°1 de l'artiste",
    top3: "Top 3 de l'artiste",
    top10: "Top 10 de l'artiste",
    deep: "Hors Top 10 de l'artiste",
  };

  const SNEP_CERT_LABELS = {
    diamant: "Disque de Diamant",
    platine: "Disque de Platine",
    or: "Disque d'Or",
    argent: "Disque d'Argent",
  };

  const ARTIST_PRESETS = [
    {
      id: "goldman-sanson-berger-gall",
      label: "Goldman · Sanson · Berger · Gall",
      artists: ["Jean-Jacques Goldman", "Véronique Sanson", "Michel Berger", "France Gall"],
    },
  ];

  // Canonical group/side-project aliases matched when selecting an artist
  const ARTIST_ALIASES = {
    "jean jacques goldman": ["fredericks goldman jones"],
  };

  const state = {
    catalog: [],
    cachedTrackIds: new Set(),
    prefetchedTrackIds: new Set(),
    upNext: [],
    roundHistory: [],
    prefs: loadPrefs(),
    round: 0,
    track: null,
    unlockedStep: 0,
    playingStep: 0,
    revealed: false,
    guesses: [],
    awardedThisRound: false,
    isPlaying: false,
    adminOpen: false,
    adminFilter: "all",
    filterDirty: false,
    dlAbort: null,
  };

  // Gapless Web Audio API engine (0ms loop splice + sample-exact crossfade + real level meter)
  let audioCtx = null;
  let analyser = null;
  let freqData = null;
  let activeSource = null;
  let activeGain = null;
  let activeUrl = "";
  let activeLoopDur = 16;
  let playOriginCtxTime = 0;
  let pausedOffset = 0;
  let playToken = 0;
  let rafId = 0;
  const bufferCache = new Map();

  // Streaming <audio> engine for seamless loop -> full-song continuation after reveal
  const fullAudio = new Audio();
  fullAudio.preload = "auto";
  fullAudio.loop = false;
  let fullMode = false;
  let fullToken = 0;
  let fullWantPlay = false;
  let fullAudioUnlocked = false;

  // Tiny silent looping WAV anchor so Android/iOS Bluetooth & steering-wheel MediaSession stay active
  const keepAliveAudio = (() => {
    const numSamples = 8000;
    const buf = new ArrayBuffer(44 + numSamples);
    const v = new DataView(buf);
    const w = (off, s) => { for (let i = 0; i < s.length; i++) v.setUint8(off + i, s.charCodeAt(i)); };
    w(0, "RIFF"); v.setUint32(4, 36 + numSamples, true); w(8, "WAVE");
    w(12, "fmt "); v.setUint32(16, 16, true); v.setUint16(20, 1, true); v.setUint16(22, 1, true);
    v.setUint32(24, 8000, true); v.setUint32(28, 8000, true); v.setUint16(32, 1, true); v.setUint16(34, 8, true);
    w(36, "data"); v.setUint32(40, numSamples, true);
    new Uint8Array(buf, 44).fill(128);
    const a = new Audio(URL.createObjectURL(new Blob([buf], { type: "audio/wav" })));
    a.loop = true;
    a.volume = 0.01;
    return a;
  })();

  function ensureAudioCtx() {
    if (!fullAudioUnlocked) {
      fullAudioUnlocked = true;
      // Unlock <audio> gesture once on mobile browsers so async full-song handoff always plays
      try {
        fullAudio.muted = true;
        const p = fullAudio.play();
        if (p && p.then) {
          p.then(() => { fullAudio.pause(); fullAudio.muted = false; }).catch(() => { fullAudio.muted = false; });
        } else {
          fullAudio.muted = false;
        }
      } catch {
        fullAudio.muted = false;
      }
    }
    if (!audioCtx) {
      const Ctx = window.AudioContext || window.webkitAudioContext;
      audioCtx = new Ctx();
      analyser = audioCtx.createAnalyser();
      analyser.fftSize = 512;
      analyser.smoothingTimeConstant = 0.78;
      analyser.connect(audioCtx.destination);
      freqData = new Uint8Array(analyser.frequencyBinCount);
    }
    if (audioCtx.state === "suspended") {
      audioCtx.resume().catch(() => {});
    }
    return audioCtx;
  }

  function loadBuffer(url) {
    if (bufferCache.has(url)) return bufferCache.get(url);
    const ctx = ensureAudioCtx();
    const p = fetch(url)
      .then((res) => {
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        return res.arrayBuffer();
      })
      .then((ab) => ctx.decodeAudioData(ab))
      .catch((err) => {
        bufferCache.delete(url);
        throw err;
      });
    bufferCache.set(url, p);
    return p;
  }

  function currentPlaybackOffset() {
    if (fullMode) {
      return Number.isFinite(fullAudio.currentTime) ? fullAudio.currentTime : pausedOffset;
    }
    if (!state.isPlaying || !audioCtx || activeLoopDur <= 0) return pausedOffset;
    const raw = audioCtx.currentTime - playOriginCtxTime;
    return ((raw % activeLoopDur) + activeLoopDur) % activeLoopDur;
  }

  function setBarScale(barEl, frac) {
    const clamped = Math.max(0, Math.min(1, Number.isFinite(frac) ? frac : 0));
    barEl.style.transform = `scaleX(${clamped})`;
  }

  function resetVuMeter() {
    el.vuMeter.classList.remove("live");
    for (let i = 0; i < vuBars.length; i++) {
      vuBars[i].style.transform = "scaleY(0.14)";
    }
  }

  function updateVuMeter() {
    if (!state.isPlaying) {
      resetVuMeter();
      return;
    }
    if (fullMode) {
      // Plain <audio> bypasses AudioContext so screen-off car playback never mutes; gentle visual motion
      el.vuMeter.classList.add("live");
      const t = performance.now() * 0.006;
      for (let i = 0; i < vuBars.length; i++) {
        const wave = 0.5 + 0.35 * Math.sin(t + i * 0.9) + 0.15 * Math.cos(t * 1.7 - i * 0.6);
        vuBars[i].style.transform = `scaleY(${Math.max(0.18, Math.min(0.95, wave)).toFixed(3)})`;
      }
      return;
    }
    if (!analyser || !freqData) {
      resetVuMeter();
      return;
    }
    analyser.getByteFrequencyData(freqData);
    el.vuMeter.classList.add("live");
    const count = vuBars.length;
    const maxBin = Math.min(freqData.length - 1, 96); // ~93 Hz..9 kHz at 48 kHz / fftSize=512
    for (let i = 0; i < count; i++) {
      // Logarithmic musical frequency spacing so kick & bass (bins 1..4) animate the low bars vividly
      const frac = count > 1 ? i / (count - 1) : 0;
      const bin = Math.min(maxBin, Math.max(1, Math.round(Math.pow(maxBin, frac))));
      const level = freqData[bin] / 255;
      const scale = Math.max(0.14, Math.min(1, 0.14 + level * 0.86));
      vuBars[i].style.transform = `scaleY(${scale.toFixed(3)})`;
    }
  }

  function tickProgress() {
    if (!state.isPlaying) {
      rafId = 0;
      resetVuMeter();
      return;
    }
    const pos = currentPlaybackOffset();
    const dur = activeLoopDur || (state.track ? state.track.duration : 16);
    const frac = dur > 0 ? Math.min(1, pos / dur) : 0;
    setBarScale(el.progressFill, frac);
    el.progressBar.setAttribute("aria-valuemax", String(Math.round(dur)));
    el.progressBar.setAttribute("aria-valuenow", String(Math.floor(pos)));
    el.timeNow.textContent = fmtTime(pos);
    el.timeTotal.textContent = fmtTime(dur);
    updateVuMeter();
    rafId = requestAnimationFrame(tickProgress);
  }

  function fadeOutAndStop(src, gain, fadeSec = 0.025, startAt = null) {
    if (!src) return;
    try {
      if (gain && audioCtx) {
        const now = startAt != null ? startAt : audioCtx.currentTime;
        if (typeof gain.gain.cancelAndHoldAtTime === "function") {
          gain.gain.cancelAndHoldAtTime(now);
        } else {
          gain.gain.cancelScheduledValues(now);
          gain.gain.setValueAtTime(Math.max(0.0001, gain.gain.value), now);
        }
        gain.gain.linearRampToValueAtTime(0.0001, now + fadeSec);
        src.stop(now + fadeSec + 0.01);
      } else {
        src.stop();
      }
    } catch {}
  }

  async function playUrlAt(url, offsetSec, fadeSec = 0.025) {
    const token = ++playToken;
    const ctx = ensureAudioCtx();
    activeUrl = url;
    let buf;
    try {
      buf = await loadBuffer(url);
    } catch {
      return;
    }
    if (token !== playToken || fullMode) return;
    if (ctx.state === "suspended") {
      try { await ctx.resume(); } catch {}
    }
    if (token !== playToken || fullMode) return;

    // Padded cyclic AAC loop points: loop strictly inside [loop_start .. loop_start + duration]
    const targetDur = state.track && state.track.duration ? state.track.duration : buf.duration;
    const loopMargin = state.track && state.track.loop_start ? state.track.loop_start : 0;
    const loopStart = loopMargin > 0 ? Math.min(Math.max(0, buf.duration - targetDur), loopMargin) : 0;
    const loopDur = Math.min(buf.duration - loopStart, targetDur > 1 ? targetDur : buf.duration);
    const loopEnd = loopStart + loopDur;

    // Schedule incoming & outgoing crossfade on the exact same future audio render quantum (t0 = now + 5 ms)
    const QUANTUM_LEAD = 0.005;
    const liveOffset = offsetSec === "live"
      ? (currentPlaybackOffset() + (state.isPlaying ? QUANTUM_LEAD : 0))
      : offsetSec;
    const safeOffset = loopDur > 0 ? ((liveOffset % loopDur) + loopDur) % loopDur : 0;

    const t0 = ctx.currentTime + QUANTUM_LEAD;
    const src = ctx.createBufferSource();
    const gain = ctx.createGain();
    src.buffer = buf;
    src.loop = true;
    src.loopStart = loopStart;
    src.loopEnd = loopEnd;
    gain.gain.setValueAtTime(fadeSec > 0 ? 0.0001 : 1.0, t0);
    if (fadeSec > 0) gain.gain.linearRampToValueAtTime(1.0, t0 + fadeSec);
    src.connect(gain);
    gain.connect(analyser || ctx.destination);
    src.start(t0, loopStart + safeOffset);

    const prevSrc = activeSource;
    const prevGain = activeGain;
    activeSource = src;
    activeGain = gain;
    activeLoopDur = loopDur;
    playOriginCtxTime = t0 - safeOffset;
    pausedOffset = safeOffset;
    state.isPlaying = true;
    fadeOutAndStop(prevSrc, prevGain, fadeSec, t0);

    keepAliveAudio.play().catch(() => {});
    if ("mediaSession" in navigator) navigator.mediaSession.playbackState = "playing";
    renderPlayButton();
    scheduleBroadcast();
    if (!rafId) rafId = requestAnimationFrame(tickProgress);
  }

  function loadPrefs() {
    try {
      const saved = JSON.parse(localStorage.getItem(STORAGE_KEY) || "{}");
      const merged = { ...defaultPrefs, ...saved };
      if (!Array.isArray(merged.artists)) merged.artists = [];
      if (!Array.isArray(merged.decades)) merged.decades = [];
      if (!Array.isArray(merged.popularities)) merged.popularities = [];
      if (!Array.isArray(merged.playedIds)) merged.playedIds = [];
      if (!Array.isArray(merged.players)) merged.players = [];
      return merged;
    } catch {
      return { ...defaultPrefs };
    }
  }

  function savePrefs() {
    try {
      localStorage.setItem(STORAGE_KEY, JSON.stringify(state.prefs));
    } catch {}
  }

  const $ = (id) => document.getElementById(id);
  const el = {
    badgeNet: $("badge-net"),
    badgeCache: $("badge-cache"),
    sepViewers: $("sep-viewers"),
    badgeViewers: $("badge-viewers"),
    emptyCatalog: $("empty-catalog"),
    emptyMsg: $("empty-msg"),
    gameArea: $("game-area"),
    roundLabel: $("round-label"),
    trackYearPill: $("track-year-pill"),
    trackMetaSep: $("track-meta-sep"),
    trackSourcePill: $("track-source-pill"),
    turntable: $("turntable"),
    vinylGrooves: $("vinyl-grooves"),
    vinylLabelNum: $("vinyl-label-num"),
    vinylLabelSub: $("vinyl-label-sub"),
    mysteryReadout: $("mystery-readout"),
    clueStrip: $("clue-strip"),
    stepEyebrow: $("step-eyebrow"),
    stepCaption: $("step-caption"),
    stepHint: $("step-hint"),
    stepsCounter: $("steps-counter"),
    stepsGrid: $("steps-grid"),
    progressBar: $("progress-bar"),
    progressFill: $("progress-fill"),
    vuMeter: $("vu-meter"),
    timeNow: $("time-now"),
    timeTotal: $("time-total"),
    revealCard: $("reveal-card"),
    revealArtist: $("reveal-artist"),
    revealTitle: $("reveal-title"),
    revealMeta: $("reveal-meta"),
    awardBox: $("award-box"),
    guessCard: $("guess-card"),
    guessCount: $("guess-count"),
    guessForm: $("guess-form"),
    guessInput: $("guess-input"),
    guessSuggestions: $("guess-suggestions"),
    guessHistory: $("guess-history"),
    btnPlay: $("btn-play"),
    btnAddStep: $("btn-add-step"),
    btnAddStepCount: $("btn-add-step-count"),
    btnOpenGuess: $("btn-open-guess"),
    btnGuessBadge: $("btn-guess-badge"),
    btnCloseGuess: $("btn-close-guess"),
    guessBackdrop: $("guess-backdrop"),
    actionRow: $("action-row"),
    btnReveal: $("btn-reveal"),
    btnPrevTrack: $("btn-prev-track"),
    btnNextTrack: $("btn-next-track"),
    statTotal: $("stat-total"),
    statCached: $("stat-cached"),
    statPct: $("stat-pct"),
    statBarFill: $("stat-bar-fill"),
    dlWrap: $("dl-progress-wrap"),
    dlFill: $("dl-progress-fill"),
    dlStatus: $("dl-status"),
    btnDlCancel: $("btn-dl-cancel"),
    filterPoolStat: $("filter-pool-stat"),
    artistPresetChips: $("artist-preset-chips"),
    artistSelectedChips: $("artist-selected-chips"),
    artistSearch: $("artist-search"),
    artistSuggestions: $("artist-suggestions"),
    decadeChips: $("decade-chips"),
    popularityChips: $("popularity-chips"),
    minStepsChips: $("min-steps-chips"),
    optClueYear: $("opt-clue-year"),
    optCluePopularity: $("opt-clue-popularity"),
    optClueArtistRank: $("opt-clue-artist-rank"),
    optClueSnep: $("opt-clue-snep"),
    optSeamless: $("opt-seamless"),
    optOfflineOnly: $("opt-offline-only"),
    optGuessBar: $("opt-guess-bar"),
    playersList: $("players-list"),
    playerForm: $("player-form"),
    playerName: $("player-name"),
    historyStat: $("history-stat"),
    navAdmin: $("nav-admin"),
    btnToggleAdmin: $("btn-toggle-admin"),
    btnLockAdmin: $("btn-lock-admin"),
    adminSearch: $("admin-search"),
    adminCount: $("admin-count"),
    adminList: $("admin-list"),
  };

  const vuBars = Array.from(el.vuMeter.querySelectorAll("span"));

  function norm(str) {
    return (str || "")
      .normalize("NFD")
      .replace(/[\u0300-\u036f]/g, "")
      .toLowerCase()
      .replace(/[^a-z0-9]+/g, " ")
      .trim();
  }

  function splitArtists(artistStr) {
    return (artistStr || "")
      .split(/\s*(?:&|,|，|\/|\bfeat\.?\b|\bft\.?\b|\bet\b)\s*/i)
      .map(norm)
      .filter((s) => s.length >= 1);
  }

  function rawSplitArtists(artistStr) {
    return (artistStr || "")
      .split(/\s*(?:&|,|，|\/|\bfeat\.?\b|\bft\.?\b|\bet\b)\s*/i)
      .map((s) => s.trim())
      .filter((s) => s.length >= 2);
  }

  function trackMatchesArtist(trackArtist, selectedArtist) {
    if (artistsMatch(trackArtist, selectedArtist)) return true;
    const aliases = ARTIST_ALIASES[norm(selectedArtist)] || [];
    return aliases.some((al) => artistsMatch(trackArtist, al));
  }

  function trackMatchesSelectedArtists(track, selectedList) {
    return selectedList.some((a) => trackMatchesArtist(track.artist, a));
  }

  function catalogArtistIndex() {
    const map = new Map();
    for (const t of state.catalog) {
      const seenTrack = new Set();
      for (const raw of rawSplitArtists(t.artist)) {
        const key = norm(raw);
        if (!key || key === "inconnu" || seenTrack.has(key)) continue;
        seenTrack.add(key);
        const cur = map.get(key);
        if (!cur) {
          map.set(key, { key, name: raw, count: 1, forms: new Map([[raw, 1]]) });
        } else {
          cur.count += 1;
          const n = (cur.forms.get(raw) || 0) + 1;
          cur.forms.set(raw, n);
          if (n > (cur.forms.get(cur.name) || 0)) cur.name = raw;
        }
      }
    }
    return Array.from(map.values()).sort((a, b) => b.count - a.count || a.name.localeCompare(b.name, "fr"));
  }

  function artistsMatch(artistA, artistB) {
    const a = splitArtists(artistA);
    const b = splitArtists(artistB);
    return a.some((x) =>
      b.some((y) => {
        if (x === y) return true;
        const minLen = Math.min(x.length, y.length);
        return minLen >= 5 && (` ${x} `.includes(` ${y} `) || ` ${y} `.includes(` ${x} `));
      })
    );
  }

  // Strip redundant "Artist - Title" prefix baked into YouTube-ripped track titles
  function displayTitle(rawTitle, rawArtist) {
    const title = (rawTitle || "").trim();
    if (!title || !rawArtist) return title;
    const m = title.match(/^(.+?)\s+[-–—|]\s+(.+)$/);
    if (!m) return title;
    const prefix = m[1].trim();
    const rest = m[2].trim();
    if (rest.length < 2) return title;
    if (artistsMatch(prefix, rawArtist)) return rest;
    const pNorm = norm(prefix);
    const aNorm = norm(rawArtist);
    if (pNorm.length >= 4 && aNorm.length >= 4) {
      if (` ${aNorm} `.includes(` ${pNorm} `) || ` ${pNorm} `.includes(` ${aNorm} `)) return rest;
      if (Math.min(pNorm.length, aNorm.length) >= 5 && (aNorm.startsWith(pNorm) || pNorm.startsWith(aNorm))) return rest;
      const pToks = pNorm.split(" ").filter((w) => w.length >= 3);
      const aSet = new Set(aNorm.split(" ").filter(Boolean));
      if (pToks.length >= 1 && pToks.every((w) => aSet.has(w))) return rest;
    }
    return title;
  }

  function freeTextMatchesArtist(query, targetArtist) {
    const q = norm(query);
    if (!q) return false;
    const qWords = new Set(q.split(" ").filter(Boolean));
    for (const part of splitArtists(targetArtist)) {
      if (q === part) return true;
      if (part.length >= 4 && (` ${q} `).includes(` ${part} `)) return true;
      const pWords = part.split(" ").filter(Boolean);
      const surname = pWords[pWords.length - 1];
      if (surname && surname.length >= 4 && qWords.has(surname)) return true;
    }
    return false;
  }

  function freeTextMatchesTitle(query, targetTitle, targetArtist = "") {
    const q = norm(query);
    if (q.length < 3) return false;
    const candidates = [norm(targetTitle), norm(displayTitle(targetTitle, targetArtist))].filter(Boolean);
    return candidates.some((t) => q === t || (t.length >= 6 && q.includes(t)));
  }

  function fmtTime(sec) {
    if (!Number.isFinite(sec) || sec < 0) return "0:00";
    const s = Math.floor(sec);
    return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
  }

  function pad2(n) {
    return String(n).padStart(2, "0");
  }

  function trackUrls(track) {
    const q = track.rev ? `?v=${encodeURIComponent(track.rev)}` : "";
    const abs = (rel) => new URL(DATA_BASE + rel + q, window.location.href).href;
    return [...track.steps.map((s) => abs(s.file)), abs(track.reveal)];
  }

  function stepUrl(track, stepOrReveal) {
    const q = track.rev ? `?v=${encodeURIComponent(track.rev)}` : "";
    const rel = stepOrReveal === "reveal" ? track.reveal : track.steps[stepOrReveal].file;
    return new URL(DATA_BASE + rel + q, window.location.href).href;
  }

  function fullTrackUrl(track) {
    return new URL(`${DATA_BASE}full/${track.id}.mp3`, window.location.href).href;
  }

  let fullCueTimer = 0;

  function stopFullAudio() {
    fullToken += 1;
    fullMode = false;
    if (fullCueTimer) {
      clearTimeout(fullCueTimer);
      fullCueTimer = 0;
    }
    try {
      fullAudio.pause();
      fullAudio.removeAttribute("src");
      fullAudio.load();
    } catch {}
  }

  fullAudio.addEventListener("ended", () => {
    if (!fullMode) return;
    state.isPlaying = false;
    pausedOffset = Number.isFinite(fullAudio.duration) ? fullAudio.duration : pausedOffset;
    if (rafId) {
      cancelAnimationFrame(rafId);
      rafId = 0;
    }
    setBarScale(el.progressFill, 1);
    el.timeNow.textContent = fmtTime(pausedOffset);
    if ("mediaSession" in navigator) navigator.mediaSession.playbackState = "paused";
    resetVuMeter();
    renderPlayButton();
    scheduleBroadcast();
  });

  function tryUpgradeToFullTrack(track) {
    if (!navigator.onLine || !track) return;
    const myToken = ++fullToken;
    fullWantPlay = true;
    if (fullCueTimer) {
      clearTimeout(fullCueTimer);
      fullCueTimer = 0;
    }
    const url = fullTrackUrl(track);
    const baseStart = Number(track.start_sec) || 0;
    // Loudness-match raw MP3 to -14 LUFS reveal without routing through AudioContext (keeps screen-off Bluetooth)
    const refGainDb = Number(track.ref_gain_db);
    fullAudio.volume = Number.isFinite(refGainDb)
      ? Math.max(0.15, Math.min(1.0, Math.pow(10, refGainDb / 20)))
      : 1.0;

    const LEAD_SEC = 0.85;
    let cueOffset = null;
    let retriedSeek = false;

    const cleanup = () => {
      fullAudio.removeEventListener("loadedmetadata", onMeta);
      fullAudio.removeEventListener("seeked", onSeeked);
      fullAudio.removeEventListener("error", onErr);
    };
    const stillValid = () =>
      myToken === fullToken &&
      state.revealed &&
      state.track &&
      state.track.id === track.id &&
      state.playingStep === "reveal";

    const onErr = () => cleanup();

    const triggerFullPlay = () => {
      if (!stillValid() || !fullWantPlay || !state.isPlaying) return;
      const activateFull = () => {
        if (!stillValid() || !fullWantPlay || !state.isPlaying) {
          try { fullAudio.pause(); } catch {}
          return;
        }
        fullMode = true;
        playToken += 1; // cancel any still-decoding reveal.m4a Web Audio handoff
        if (Number.isFinite(fullAudio.duration) && fullAudio.duration > 0) {
          activeLoopDur = fullAudio.duration;
        }
        fadeOutAndStop(activeSource, activeGain, 0.04);
        activeSource = null;
        activeGain = null;
        keepAliveAudio.pause();
        state.isPlaying = true;
        if ("mediaSession" in navigator) navigator.mediaSession.playbackState = "playing";
        renderPlayButton();
        if (!rafId) rafId = requestAnimationFrame(tickProgress);
        scheduleBroadcast();
      };
      fullAudio.muted = false;
      fullAudio.play().then(activateFull).catch(() => {});
    };

    const onSeeked = () => {
      if (!stillValid()) { cleanup(); return; }
      if (!(fullWantPlay || state.isPlaying)) {
        cleanup();
        fullMode = true;
        playToken += 1;
        if (Number.isFinite(fullAudio.duration) && fullAudio.duration > 0) {
          activeLoopDur = fullAudio.duration;
        }
        pausedOffset = fullAudio.currentTime;
        el.timeNow.textContent = fmtTime(pausedOffset);
        el.timeTotal.textContent = fmtTime(activeLoopDur);
        setBarScale(el.progressFill, activeLoopDur > 0 ? pausedOffset / activeLoopDur : 0);
        return;
      }

      const loopDur = activeLoopDur || (Number(track.duration) || 16);
      const nowOff = currentPlaybackOffset();
      if (cueOffset !== null && loopDur > 2) {
        const waitSec = ((cueOffset - nowOff) % loopDur + loopDur) % loopDur;
        if (waitSec <= LEAD_SEC + 0.35) {
          cleanup();
          // Pre-cued ahead of live playback: fire play() right as reveal.m4a reaches cueOffset!
          const delayMs = Math.max(0, Math.round((waitSec - 0.035) * 1000));
          if (delayMs > 12) {
            fullCueTimer = setTimeout(() => {
              fullCueTimer = 0;
              triggerFullPlay();
            }, delayMs);
          } else {
            triggerFullPlay();
          }
          return;
        }
        if (!retriedSeek) {
          // Slow network missed the first cue window: re-cue once to live position and go
          retriedSeek = true;
          cueOffset = null;
          const dur = fullAudio.duration;
          const target = Math.min(Math.max(0, baseStart + nowOff), Math.max(0, dur - 0.5));
          try {
            fullAudio.currentTime = target;
            return;
          } catch {}
        }
      }
      cleanup();
      triggerFullPlay();
    };

    const onMeta = () => {
      if (!stillValid()) { cleanup(); return; }
      const dur = fullAudio.duration;
      if (!Number.isFinite(dur) || dur <= baseStart + 1) { cleanup(); return; }
      const loopDur = activeLoopDur || (Number(track.duration) || 16);
      const liveOffset = state.isPlaying ? currentPlaybackOffset() : pausedOffset;
      if (state.isPlaying && loopDur > 2) {
        cueOffset = (liveOffset + LEAD_SEC) % loopDur;
        const target = Math.min(Math.max(0, baseStart + cueOffset), Math.max(0, dur - 0.5));
        try {
          fullAudio.currentTime = target;
        } catch {
          cleanup();
        }
      } else {
        cueOffset = null;
        const target = Math.min(Math.max(0, baseStart + liveOffset), Math.max(0, dur - 0.5));
        try {
          fullAudio.currentTime = target;
        } catch {
          cleanup();
        }
      }
    };

    fullAudio.pause();
    fullAudio.addEventListener("loadedmetadata", onMeta);
    fullAudio.addEventListener("seeked", onSeeked);
    fullAudio.addEventListener("error", onErr);
    fullAudio.src = url;
    fullAudio.load();
  }

  // Two-tap inline confirmation guard for destructive actions (prevents accidental car taps)
  function wireGuardedAction(btn, confirmText, action) {
    let timer = 0;
    const labelTarget = () => btn.querySelector(".btn-label") || btn;
    const origText = labelTarget().textContent;

    function reset() {
      clearTimeout(timer);
      timer = 0;
      btn.classList.remove("confirming");
      labelTarget().textContent = origText;
    }

    btn.addEventListener("click", () => {
      if (btn.classList.contains("confirming")) {
        reset();
        action();
        return;
      }
      btn.classList.add("confirming");
      labelTarget().textContent = confirmText;
      timer = setTimeout(reset, 3200);
    });
  }

  function switchTab(tab) {
    document.querySelectorAll(".nav-btn").forEach((b) => b.classList.toggle("active", b.dataset.tab === tab));
    document.querySelectorAll(".view").forEach((v) => v.classList.toggle("active", v.id === `view-${tab}`));
    if (tab === "admin") renderAdminList();
    if (tab === "play" && state.filterDirty) {
      state.filterDirty = false;
      state.upNext = [];
      const pool = filteredPool();
      if (!state.track || !pool.some((t) => t.id === state.track.id)) {
        pickNextTrack();
      } else {
        refillUpNext(state.track.id);
        schedulePrefetch();
      }
    }
  }

  function updateNetworkBadge() {
    const online = navigator.onLine;
    const dot = el.badgeNet.querySelector(".dot");
    const txt = el.badgeNet.querySelector(".status-text");
    if (dot) dot.className = `dot ${online ? "ok" : "warn"}`;
    if (txt) txt.textContent = online ? "En ligne" : "Hors-ligne";
  }

  async function refreshCachedIds() {
    state.cachedTrackIds.clear();
    state.prefetchedTrackIds.clear();
    if ("caches" in window) {
      try {
        const cache = await caches.open(AUDIO_CACHE);
        const keys = await cache.keys();
        const cachedSet = new Set(keys.map((r) => r.url));
        for (const track of state.catalog) {
          if (trackUrls(track).every((u) => cachedSet.has(u))) {
            state.cachedTrackIds.add(track.id);
          }
        }
      } catch {}
      try {
        const pCache = await caches.open(PREFETCH_CACHE);
        const pKeys = await pCache.keys();
        const pSet = new Set(pKeys.map((r) => r.url));
        for (const track of state.catalog) {
          if (trackUrls(track).every((u) => pSet.has(u))) {
            state.prefetchedTrackIds.add(track.id);
          }
        }
      } catch {}
    }

    const total = state.catalog.length;
    const cached = state.cachedTrackIds.size;
    const pct = total > 0 ? Math.round((cached / total) * 100) : 0;

    el.badgeCache.textContent = `${cached} hors-ligne`;
    el.statTotal.textContent = String(total);
    el.statCached.textContent = String(cached);
    el.statPct.textContent = `${pct} %`;
    setBarScale(el.statBarFill, total > 0 ? cached / total : 0);

    if (state.track) updateTrackSourcePill();
    if (state.adminOpen) renderAdminList();
  }

  async function loadCatalog() {
    try {
      const res = await fetch(`${DATA_BASE}catalog.json`, { cache: "no-store" });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      state.catalog = Array.isArray(data.tracks) ? data.tracks : [];
    } catch {
      state.catalog = [];
    }
    await refreshCachedIds();
    renderArtistFilter();
    renderDecadeChips();
    renderPopularityChips();
    renderSettings();
    if (state.catalog.length === 0) {
      el.emptyCatalog.classList.remove("hidden");
      el.gameArea.classList.add("hidden");
      el.emptyMsg.textContent = navigator.onLine
        ? "Aucun titre n'a encore été généré dans le catalogue. Lancez le pipeline audio puis copiez les extraits."
        : "Aucun pack hors-ligne n'est encore enregistré sur cet appareil.";
    } else {
      el.emptyCatalog.classList.add("hidden");
      el.gameArea.classList.remove("hidden");
      if (!state.track) pickNextTrack();
    }
  }

  function filteredPool() {
    return state.catalog.filter((t) => {
      if (state.prefs.offlineOnly && !state.cachedTrackIds.has(t.id)) return false;
      if (!navigator.onLine && !state.cachedTrackIds.has(t.id) && !state.prefetchedTrackIds.has(t.id)) return false;
      if (state.prefs.minSteps > 0 && t.steps.length < state.prefs.minSteps) return false;
      if (state.prefs.decades.length > 0 && !state.prefs.decades.includes(t.decade || "autre")) return false;
      if (state.prefs.popularities.length > 0 && !state.prefs.popularities.includes(t.popularity_tier || "")) return false;
      if (state.prefs.artists.length > 0 && !trackMatchesSelectedArtists(t, state.prefs.artists)) return false;
      return true;
    });
  }

  let prefetchRunId = 0;

  function refillUpNext(excludeId = null) {
    const pool = filteredPool();
    const poolIds = new Set(pool.map((t) => t.id));
    const played = new Set(state.prefs.playedIds);

    const next = [];
    const seen = new Set();
    if (excludeId) seen.add(excludeId);
    for (const id of state.upNext) {
      if (poolIds.has(id) && !played.has(id) && !seen.has(id)) {
        next.push(id);
        seen.add(id);
      }
    }

    const remaining = pool.filter((t) => !played.has(t.id) && !seen.has(t.id));
    // Prefer already-prefetched items first if offline/reloaded, otherwise pure shuffle
    while (next.length < PREFETCH_AHEAD && remaining.length > 0) {
      const idx = Math.floor(Math.random() * remaining.length);
      const picked = remaining.splice(idx, 1)[0];
      next.push(picked.id);
    }
    state.upNext = next;
  }

  async function schedulePrefetch() {
    if (!navigator.onLine || !("caches" in window) || state.dlAbort) return;
    const myRun = ++prefetchRunId;
    const byId = new Map(state.catalog.map((t) => [t.id, t]));
    const targets = [];
    if (state.track) targets.push(state.track);
    for (const id of state.upNext) {
      const t = byId.get(id);
      if (t) targets.push(t);
    }
    if (targets.length === 0) return;

    try {
      const cache = await caches.open(PREFETCH_CACHE);
      const keepUrls = new Set();
      targets.forEach((t) => trackUrls(t).forEach((u) => keepUrls.add(u)));

      // Evict old tracks outside the rolling 10-track window so phone storage stays tiny (~25 MB)
      const existingKeys = await cache.keys();
      const cachedUrls = new Set();
      for (const req of existingKeys) {
        if (!keepUrls.has(req.url)) {
          await cache.delete(req);
        } else {
          cachedUrls.add(req.url);
        }
      }
      state.prefetchedTrackIds.clear();
      for (const t of targets) {
        if (trackUrls(t).every((u) => cachedUrls.has(u))) {
          state.prefetchedTrackIds.add(t.id);
        }
      }

      for (const track of targets) {
        if (myRun !== prefetchRunId || !navigator.onLine || state.dlAbort) return;
        if (state.cachedTrackIds.has(track.id) || state.prefetchedTrackIds.has(track.id)) continue;
        const urls = trackUrls(track);
        let allOk = true;
        for (const u of urls) {
          if (myRun !== prefetchRunId || !navigator.onLine || state.dlAbort) return;
          if (cachedUrls.has(u)) continue;
          try {
            const resp = await fetch(u);
            if (resp.ok) {
              await cache.put(u, resp);
              cachedUrls.add(u);
            } else {
              allOk = false;
            }
          } catch {
            return; // Network dropped mid-prefetch -> stop quietly until back online
          }
        }
        if (allOk) {
          state.prefetchedTrackIds.add(track.id);
          if (state.track && state.track.id === track.id) updateTrackSourcePill();
        }
      }
    } catch {}
  }

  function markTrackSolved(trackId) {
    if (!trackId || state.prefs.playedIds.includes(trackId)) return;
    state.prefs.playedIds.push(trackId);
    savePrefs();
    renderHistoryStat();
    if (state.adminOpen) renderAdminList();
  }

  function renderPrevButton() {
    if (!el.btnPrevTrack) return;
    el.btnPrevTrack.classList.toggle("hidden", state.roundHistory.length === 0);
  }

  function startTrack(chosen, autoplay = false, opts = {}) {
    stopAudio();
    el.emptyCatalog.classList.add("hidden");
    el.gameArea.classList.remove("hidden");

    if (state.track && !opts.fromHistory) {
      state.roundHistory.push({
        track: state.track,
        round: state.round,
        unlockedStep: state.unlockedStep,
        playingStep: state.playingStep,
        revealed: state.revealed,
        guesses: [...state.guesses],
        awardedThisRound: state.awardedThisRound,
      });
      if (state.roundHistory.length > 20) state.roundHistory.shift();
    }

    if (opts.restore) {
      state.round = opts.restore.round;
      state.track = chosen;
      state.unlockedStep = opts.restore.unlockedStep;
      state.playingStep = opts.restore.playingStep;
      state.revealed = opts.restore.revealed;
      state.guesses = [...opts.restore.guesses];
      state.awardedThisRound = opts.restore.awardedThisRound;
    } else {
      state.round += 1;
      state.track = chosen;
      state.unlockedStep = 0;
      state.playingStep = 0;
      state.revealed = false;
      state.guesses = [];
      state.awardedThisRound = false;
    }

    el.guessInput.value = "";
    el.guessSuggestions.innerHTML = "";
    setGuessSheetOpen(false);

    bufferCache.clear();
    pausedOffset = 0;
    activeLoopDur = chosen.duration || 16;
    activeUrl = stepUrl(chosen, state.playingStep);

    if (autoplay) {
      playUrlAt(activeUrl, 0, 0.015);
    } else if (audioCtx) {
      loadBuffer(activeUrl).catch(() => {});
    }
    preloadNext();
    renderPrevButton();
    renderRound();
    updateMediaSession();
    renderHistoryStat();
    if (state.adminOpen) renderAdminList();
    scheduleBroadcast();
  }

  function goPrevTrack() {
    if (state.roundHistory.length === 0) return;
    const prev = state.roundHistory.pop();
    if (state.track && !state.revealed && !state.upNext.includes(state.track.id)) {
      state.upNext.unshift(state.track.id);
    }
    startTrack(prev.track, false, { fromHistory: true, restore: prev });
  }

  function pickNextTrack() {
    stopAudio();
    const pool = filteredPool();
    if (pool.length === 0) {
      el.emptyCatalog.classList.remove("hidden");
      el.gameArea.classList.add("hidden");
      el.emptyMsg.textContent = !navigator.onLine
        ? "Aucun titre hors-ligne ne correspond aux filtres sélectionnés."
        : "Aucun titre du catalogue ne correspond aux filtres sélectionnés.";
      return;
    }

    const poolById = new Map(pool.map((t) => [t.id, t]));
    const curId = state.track ? state.track.id : null;
    refillUpNext(curId);

    if (state.upNext.length === 0) {
      const played = new Set(state.prefs.playedIds);
      const unplayed = pool.filter((t) => !played.has(t.id));
      if (unplayed.length === 0) {
        const poolIds = new Set(pool.map((t) => t.id));
        state.prefs.playedIds = state.prefs.playedIds.filter((id) => !poolIds.has(id));
        savePrefs();
      }
      refillUpNext(pool.length > 1 ? curId : null);
    }

    const nextId = state.upNext.shift();
    const chosen = (nextId && poolById.get(nextId)) || pool[Math.floor(Math.random() * pool.length)];
    refillUpNext(chosen.id);
    startTrack(chosen, false);
    schedulePrefetch();
  }

  function preloadNext() {
    if (!state.track || !audioCtx) return;
    const targets = [];
    if (!state.revealed) {
      if (state.unlockedStep + 1 < state.track.steps.length) {
        targets.push(stepUrl(state.track, state.unlockedStep + 1));
      }
      targets.push(stepUrl(state.track, "reveal"));
    }
    targets.forEach((u) => loadBuffer(u).catch(() => {}));
  }

  function switchAudioTo(url, keepPosition) {
    const useLive = keepPosition && state.prefs.seamless && state.isPlaying;
    playUrlAt(url, useLive ? "live" : 0, useLive ? 0.025 : 0.015);
  }

  function pauseAudio() {
    fullWantPlay = false;
    if (fullCueTimer) {
      clearTimeout(fullCueTimer);
      fullCueTimer = 0;
    }
    if (!fullMode) fullToken += 1;
    if (!state.isPlaying) return;
    pausedOffset = currentPlaybackOffset();
    playToken += 1;
    if (fullMode) {
      try { fullAudio.pause(); } catch {}
    } else {
      fadeOutAndStop(activeSource, activeGain, 0.015);
      activeSource = null;
      activeGain = null;
    }
    state.isPlaying = false;
    keepAliveAudio.pause();
    if ("mediaSession" in navigator) navigator.mediaSession.playbackState = "paused";
    if (rafId) {
      cancelAnimationFrame(rafId);
      rafId = 0;
    }
    resetVuMeter();
    renderPlayButton();
    scheduleBroadcast();
  }

  function stopAudio() {
    playToken += 1;
    stopFullAudio();
    fadeOutAndStop(activeSource, activeGain, 0.01);
    activeSource = null;
    activeGain = null;
    pausedOffset = 0;
    state.isPlaying = false;
    keepAliveAudio.pause();
    if ("mediaSession" in navigator) navigator.mediaSession.playbackState = "paused";
    if (rafId) {
      cancelAnimationFrame(rafId);
      rafId = 0;
    }
    setBarScale(el.progressFill, 0);
    el.progressBar.setAttribute("aria-valuenow", "0");
    el.timeNow.textContent = "0:00";
    resetVuMeter();
    renderPlayButton();
  }

  function seekTo(sec) {
    if (!state.track) return;
    const dur = activeLoopDur || state.track.duration || 16;
    const clamped = Math.max(0, Math.min(dur, sec));
    const frac = dur > 0 ? clamped / dur : 0;
    pausedOffset = clamped;
    setBarScale(el.progressFill, frac);
    el.progressBar.setAttribute("aria-valuenow", String(Math.floor(clamped)));
    el.timeNow.textContent = fmtTime(clamped);
    if (fullMode) {
      try { fullAudio.currentTime = clamped; } catch {}
      scheduleBroadcast();
      return;
    }
    if (fullCueTimer) {
      clearTimeout(fullCueTimer);
      fullCueTimer = 0;
      fullToken += 1;
    }
    if (state.isPlaying) {
      playUrlAt(stepUrl(state.track, state.playingStep), clamped, 0.015);
    } else {
      scheduleBroadcast();
    }
  }

  function togglePlay() {
    if (!state.track) return;
    if (state.isPlaying) {
      pauseAudio();
    } else if (fullMode) {
      if (fullAudio.ended) {
        fullAudio.currentTime = state.track.start_sec || 0;
      }
      fullAudio.muted = false;
      fullAudio.play().then(() => {
        state.isPlaying = true;
        if ("mediaSession" in navigator) navigator.mediaSession.playbackState = "playing";
        renderPlayButton();
        if (!rafId) rafId = requestAnimationFrame(tickProgress);
        scheduleBroadcast();
      }).catch(() => {});
    } else {
      const url = stepUrl(state.track, state.playingStep);
      playUrlAt(url, pausedOffset, 0.015);
      preloadNext();
    }
  }

  function addInstrument() {
    if (!state.track || state.revealed) return;
    if (state.unlockedStep + 1 >= state.track.steps.length) {
      revealAnswer();
      return;
    }
    state.unlockedStep += 1;
    state.playingStep = state.unlockedStep;
    switchAudioTo(stepUrl(state.track, state.playingStep), true);
    preloadNext();
    renderRound();
    updateMediaSession();
    scheduleBroadcast();
  }

  function advanceStepOnWrongGuess() {
    if (!state.track || state.revealed) return;
    if (state.unlockedStep + 1 < state.track.steps.length) {
      state.unlockedStep += 1;
      state.playingStep = state.unlockedStep;
      switchAudioTo(stepUrl(state.track, state.playingStep), true);
      preloadNext();
      updateMediaSession();
    }
    renderRound();
    scheduleBroadcast();
  }

  function selectStep(index) {
    if (!state.track || index > state.unlockedStep) return;
    if (fullMode) {
      stopFullAudio();
      pausedOffset = 0;
      activeLoopDur = state.track.duration || 16;
    }
    state.playingStep = index;
    switchAudioTo(stepUrl(state.track, index), true);
    renderRound();
    scheduleBroadcast();
  }

  function revealAnswer() {
    if (!state.track) return;
    state.revealed = true;
    state.unlockedStep = state.track.steps.length - 1;
    state.playingStep = "reveal";
    setGuessSheetOpen(false);
    // Start reveal loop immediately (0ms gap & offline fallback), then seamlessly exit loop into full song
    switchAudioTo(stepUrl(state.track, "reveal"), true);
    tryUpgradeToFullTrack(state.track);
    renderRound();
    updateMediaSession();
    scheduleBroadcast();
  }

  function setGuessSheetOpen(open) {
    if (!el.guessCard || !el.guessBackdrop) return;
    el.guessCard.classList.toggle("open", open);
    el.guessBackdrop.classList.toggle("open", open);
    if (open && !state.revealed) {
      setTimeout(() => el.guessInput.focus(), 80);
    }
  }

  function updateMediaSession() {
    if (!("mediaSession" in navigator) || !state.track) return;
    // Anti-spoiler: never expose real song title on Bluetooth / car dashboard before reveal
    if (state.revealed) {
      navigator.mediaSession.metadata = new MediaMetadata({
        title: displayTitle(state.track.title, state.track.artist),
        artist: state.track.artist,
        album: state.track.year ? `Jundle (${state.track.year})` : "Jundle",
      });
    } else {
      navigator.mediaSession.metadata = new MediaMetadata({
        title: `Jundle — Manche ${pad2(state.round)}`,
        artist: "Morceau mystère",
        album: `Piste ${state.unlockedStep + 1} sur ${state.track.steps.length}`,
      });
    }
    navigator.mediaSession.setActionHandler("play", () => { if (!state.isPlaying) togglePlay(); });
    navigator.mediaSession.setActionHandler("pause", () => pauseAudio());
    navigator.mediaSession.setActionHandler("previoustrack", () => {
      if (state.roundHistory.length > 0) goPrevTrack();
    });
    navigator.mediaSession.setActionHandler("nexttrack", () => {
      if (state.revealed) pickNextTrack();
      else addInstrument();
    });
  }

  function updateTrackSourcePill() {
    const id = state.track ? state.track.id : null;
    const cached = id && state.cachedTrackIds.has(id);
    const prefetched = id && state.prefetchedTrackIds.has(id);
    const dot = el.trackSourcePill.querySelector(".dot");
    const txt = el.trackSourcePill.querySelector(".status-text");
    if (dot) dot.className = `dot ${cached || prefetched ? "ok" : ""}`;
    if (txt) txt.textContent = cached ? "Hors-ligne" : prefetched ? "Préchargé" : "NAS";
  }

  function renderPlayButton() {
    el.btnPlay.innerHTML = `${iconSvg(state.isPlaying ? "pause" : "play")}<span class="btn-label">${state.isPlaying ? "Pause" : "Écouter"}</span>`;
    el.btnPlay.classList.toggle("playing", state.isPlaying);
    el.turntable.classList.toggle("is-playing", state.isPlaying);
  }

  function renderVinyl(track) {
    const count = track.steps.length;
    const minR = 52;
    const maxR = 88;
    const span = count > 1 ? (maxR - minR) / (count - 1) : 0;

    let svg = "";
    for (let i = 0; i < count; i++) {
      // Outer ring = step 1, inner rings = progressively added instruments (like a real record)
      const r = count > 1 ? maxR - i * span : 70;
      const unlocked = i <= state.unlockedStep || state.revealed;
      const active = state.playingStep === i || (state.revealed && state.playingStep === "reveal");
      const stroke = active ? "#e86440" : "#efe9de";
      const opacity = active ? (state.revealed ? 0.55 : 0.92) : unlocked ? 0.28 : 0.08;
      const width = active ? 2.2 : unlocked ? 1.5 : 1.1;
      svg += `<circle cx="116" cy="122" r="${r.toFixed(1)}" fill="none" stroke="${stroke}" stroke-opacity="${opacity}" stroke-width="${width}"/>`;
    }
    el.vinylGrooves.innerHTML = svg;
    el.vinylLabelNum.textContent = `N° ${pad2(state.round)}`;
    const showYr = state.prefs.showYear || state.revealed;
    el.vinylLabelSub.textContent = (showYr && track.year)
      ? String(track.year)
      : `${state.unlockedStep + 1} / ${count}`;
  }

  function activeCluesForTrack(track) {
    if (!track) return [];
    const clues = [];
    if (state.prefs.showPopularity && track.popularity_tier && POPULARITY_LABELS[track.popularity_tier]) {
      clues.push({
        kind: "popularity",
        key: track.popularity_tier,
        prefix: "Popularité",
        label: POPULARITY_LABELS[track.popularity_tier],
      });
    }
    if (state.prefs.showArtistRank && track.artist_rank_tier && ARTIST_RANK_LABELS[track.artist_rank_tier]) {
      clues.push({
        kind: "artist_rank",
        key: track.artist_rank_tier,
        label: ARTIST_RANK_LABELS[track.artist_rank_tier],
      });
    }
    if (state.prefs.showSnep && track.snep_cert) {
      const ck = String(track.snep_cert).toLowerCase();
      clues.push({
        kind: "snep",
        key: ck,
        label: SNEP_CERT_LABELS[ck] || `Disque ${track.snep_cert}`,
      });
    }
    return clues;
  }

  const POPULARITY_LEVELS = { culte: 4, hit: 3, connu: 2, pepite: 1 };
  const ARTIST_RANK_SHORT = {
    top1: "N°1 artiste",
    top3: "Top 3 artiste",
    top10: "Top 10 artiste",
    deep: "Hors Top 10",
  };

  function renderClueStrip(track) {
    if (!el.clueStrip) return;
    const clues = activeCluesForTrack(track);
    if (clues.length === 0) {
      el.clueStrip.innerHTML = "";
      el.clueStrip.classList.add("hidden");
      return;
    }
    el.clueStrip.innerHTML = clues.map((c) => {
      if (c.kind === "popularity") {
        const lvl = POPULARITY_LEVELS[c.key] || 2;
        let bars = "";
        for (let i = 1; i <= 4; i++) bars += `<i class="${i <= lvl ? "on" : ""}"></i>`;
        return `<span class="clue-pill clue-tier-${escapeHtml(c.key)}"><span class="pop-meter pop-${escapeHtml(c.key)}" aria-hidden="true">${bars}</span><span>${escapeHtml(c.label)}</span></span>`;
      }
      if (c.kind === "artist_rank") {
        const dot = c.key === "top1" ? '<span class="dot accent" aria-hidden="true"></span>' : "";
        return `<span class="clue-pill clue-rank-${escapeHtml(c.key)}">${dot}<span>${escapeHtml(ARTIST_RANK_SHORT[c.key] || c.label)}</span></span>`;
      }
      return `<span class="clue-pill clue-snep"><span class="cert-dot cert-${escapeHtml(c.key)}" aria-hidden="true"></span><span>${escapeHtml(c.label)}</span></span>`;
    }).join("");
    el.clueStrip.classList.remove("hidden");
  }

  function renderGuessHistory() {
    el.guessHistory.innerHTML = "";
    const count = state.guesses.length;
    el.guessCount.textContent = count > 0 ? `${count} ${count > 1 ? "essais" : "essai"}` : "";

    state.guesses.forEach((g) => {
      const dotClass = g.status === "right" ? "ok" : g.status === "artist" ? "warn" : "negative";
      const row = document.createElement("div");
      const titleText = g.title || g.label;
      row.className = `guess-row ${g.status}`;
      if (g.artist) {
        row.innerHTML = `
          <div class="guess-top">
            <span class="dot ${dotClass}" aria-hidden="true"></span>
            <span class="guess-title">${escapeHtml(titleText)}</span>
          </div>
          <div class="guess-sub">
            <span class="guess-artist">${escapeHtml(g.artist)}</span>
            <span class="guess-badge">${escapeHtml(g.badge)}</span>
          </div>
        `;
      } else {
        row.innerHTML = `
          <div class="guess-inline">
            <span class="guess-top">
              <span class="dot ${dotClass}" aria-hidden="true"></span>
              <span class="guess-title">${escapeHtml(titleText)}</span>
            </span>
            <span class="guess-badge">${escapeHtml(g.badge)}</span>
          </div>
        `;
      }
      el.guessHistory.appendChild(row);
    });
  }

  function renderRound() {
    if (!state.track) return;
    const t = state.track;
    const totalSteps = t.steps.length;

    el.roundLabel.textContent = `Manche ${pad2(state.round)}`;
    el.timeTotal.textContent = fmtTime(t.duration);
    el.progressBar.setAttribute("aria-valuemax", String(Math.round(t.duration || 16)));

    const showYr = state.prefs.showYear || state.revealed;
    if (showYr && t.year) {
      el.trackYearPill.textContent = String(t.year);
      el.trackYearPill.classList.remove("hidden");
      el.trackMetaSep.classList.remove("hidden");
    } else {
      el.trackYearPill.classList.add("hidden");
      el.trackMetaSep.classList.add("hidden");
    }
    updateTrackSourcePill();
    renderVinyl(t);
    renderClueStrip(t);

    // Mixer rows (tapping the very next locked step unlocks it directly!)
    el.stepsCounter.textContent = `${state.revealed ? totalSteps : state.unlockedStep + 1} / ${totalSteps}`;
    el.stepsGrid.innerHTML = "";
    t.steps.forEach((step, idx) => {
      const unlocked = idx <= state.unlockedStep || state.revealed;
      const nextUnlockable = !unlocked && !state.revealed && idx === state.unlockedStep + 1;
      const current = state.playingStep === idx;
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = `track-row ${unlocked ? "unlocked" : nextUnlockable ? "next-unlockable" : "locked"} ${current ? "current" : ""}`;
      btn.disabled = !unlocked && !nextUnlockable;
      const iconHtml = unlocked ? iconSvg(step.instrument) : nextUnlockable ? iconSvg("plus") : iconSvg("lock");
      const labelText = unlocked ? step.label : `Piste ${idx + 1}`;
      const stateHtml = current
        ? `<span class="track-state"><span class="dot accent" aria-hidden="true"></span><span>En écoute</span></span>`
        : unlocked
        ? `<span class="track-state"><span class="dot" aria-hidden="true"></span></span>`
        : nextUnlockable
        ? `<span class="track-state">Débloquer</span>`
        : `<span class="track-state"></span>`;

      btn.innerHTML = `
        <span class="track-idx">${pad2(idx + 1)}</span>
        ${iconHtml}
        <span class="track-label">${escapeHtml(labelText)}</span>
        ${stateHtml}
      `;
      if (unlocked) btn.addEventListener("click", () => selectStep(idx));
      else if (nextUnlockable) btn.addEventListener("click", addInstrument);
      el.stepsGrid.appendChild(btn);
    });

    // Deck readout (Mystery vs Revealed)
    if (state.revealed) {
      el.mysteryReadout.classList.add("hidden");
      el.revealCard.classList.remove("hidden");
      el.revealArtist.textContent = t.artist;
      el.revealTitle.textContent = displayTitle(t.title, t.artist);
      el.revealMeta.textContent = [
        t.year ? String(t.year) : null,
        t.bpm ? `${t.bpm} BPM` : null,
        `${totalSteps} ${totalSteps > 1 ? "pistes" : "piste"}`,
      ]
        .filter(Boolean)
        .join(" · ");
      renderAwardButtons();
    } else {
      el.revealCard.classList.add("hidden");
      el.mysteryReadout.classList.remove("hidden");
      const cur = t.steps[state.playingStep] || t.steps[0];
      el.stepEyebrow.textContent = `Piste ${state.playingStep + 1} sur ${totalSteps}`;
      el.stepCaption.textContent = cur.label;
      el.stepHint.textContent = state.unlockedStep === 0
        ? "Écoutez la boucle puis ajoutez les instruments"
        : `${state.unlockedStep + 1} instruments cumulés dans l'extrait`;
    }

    // Next instrument CTA
    const hasMore = !state.revealed && state.unlockedStep + 1 < totalSteps;
    const addLabel = el.btnAddStep.querySelector(".btn-label");
    el.btnAddStep.disabled = state.revealed;
    if (hasMore) {
      addLabel.textContent = "Piste";
      el.btnAddStepCount.textContent = `${state.unlockedStep + 2}/${totalSteps}`;
      el.btnAddStepCount.classList.remove("hidden");
    } else if (state.revealed) {
      addLabel.textContent = "Pistes ouvertes";
      el.btnAddStepCount.classList.add("hidden");
    } else {
      addLabel.textContent = "Révéler";
      el.btnAddStepCount.classList.add("hidden");
    }
    el.btnReveal.disabled = state.revealed;

    // Guess panel & mobile trigger visibility
    const showGuessCard = state.prefs.showGuessBar && (!state.revealed || state.guesses.length > 0);
    el.guessCard.classList.toggle("hidden", !showGuessCard);
    el.guessForm.classList.toggle("hidden", state.revealed);
    if (el.btnOpenGuess && el.actionRow) {
      const showTrigger = state.prefs.showGuessBar && (!state.revealed || state.guesses.length > 0);
      el.btnOpenGuess.classList.toggle("hidden", !showTrigger);
      el.actionRow.classList.toggle("single", !showTrigger);
      if (el.btnGuessBadge) {
        el.btnGuessBadge.textContent = String(state.guesses.length);
        el.btnGuessBadge.classList.toggle("hidden", state.guesses.length === 0);
      }
    }
    if (state.revealed) el.guessSuggestions.innerHTML = "";
    renderGuessHistory();

    renderPlayButton();
  }

  function potentialPoints() {
    if (!state.track) return 1;
    return Math.max(1, state.track.steps.length - state.unlockedStep);
  }

  function renderAwardButtons() {
    if (state.prefs.players.length === 0) {
      el.awardBox.classList.add("hidden");
      return;
    }
    el.awardBox.classList.remove("hidden");
    if (state.awardedThisRound) {
      el.awardBox.innerHTML = `<span class="award-done">${iconSvg("check")}<span>Points attribués</span></span>`;
      return;
    }
    const pts = potentialPoints();
    el.awardBox.innerHTML = "";
    state.prefs.players.forEach((p, idx) => {
      const b = document.createElement("button");
      b.type = "button";
      b.className = "award-btn";
      b.innerHTML = `<span class="award-pts">+${pts}</span><span>${escapeHtml(p.name)}</span>`;
      b.addEventListener("click", () => {
        state.prefs.players[idx].score += pts;
        state.awardedThisRound = true;
        if (state.track) markTrackSolved(state.track.id);
        savePrefs();
        renderPlayers();
        renderAwardButtons();
        scheduleBroadcast();
      });
      el.awardBox.appendChild(b);
    });
  }

  // Smart search & Bandle-style feedback
  function getMatchingSuggestions(rawQuery) {
    const q = norm(rawQuery);
    if (q.length < 2) return [];
    const tokens = q.split(" ").filter(Boolean);
    const guessedIds = new Set(state.guesses.map((g) => g.trackId).filter(Boolean));
    return state.catalog
      .filter((t) => {
        if (guessedIds.has(t.id)) return false;
        const hay = norm(`${t.artist} ${t.title}`);
        return tokens.every((tok) => hay.includes(tok));
      })
      .slice(0, 8);
  }

  function onGuessInput() {
    const matches = getMatchingSuggestions(el.guessInput.value);
    el.guessSuggestions.innerHTML = "";
    matches.forEach((m) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "suggestion-item";
      const clean = displayTitle(m.title, m.artist);
      btn.innerHTML = `<span class="suggestion-title">${escapeHtml(clean)}</span><span class="suggestion-artist">${escapeHtml(m.artist)}</span>`;
      btn.addEventListener("click", () => submitTrackGuess(m));
      el.guessSuggestions.appendChild(btn);
    });
  }

  function submitTrackGuess(chosen) {
    if (!state.track || state.revealed) return;
    el.guessSuggestions.innerHTML = "";
    el.guessInput.value = "";

    const target = state.track;
    const clean = displayTitle(chosen.title, chosen.artist);
    const label = `${clean} — ${chosen.artist}`;

    if (chosen.id === target.id) {
      state.guesses.unshift({ status: "right", title: clean, artist: chosen.artist, label, badge: "Trouvé", trackId: chosen.id });
      markTrackSolved(target.id);
      revealAnswer();
      return;
    }

    if (artistsMatch(chosen.artist, target.artist)) {
      state.guesses.unshift({
        status: "artist",
        title: clean,
        artist: chosen.artist,
        label,
        badge: "Bon artiste, autre titre",
        trackId: chosen.id,
      });
      advanceStepOnWrongGuess();
      return;
    }

    let badge = "Autre morceau";
    if (chosen.year && target.year && chosen.year !== target.year) {
      badge = target.year > chosen.year ? `Après ${chosen.year}` : `Avant ${chosen.year}`;
    }
    state.guesses.unshift({ status: "wrong", title: clean, artist: chosen.artist, label, badge, trackId: chosen.id });
    advanceStepOnWrongGuess();
  }

  function submitFreeTextGuess(rawText) {
    if (!state.track || state.revealed) return;
    const text = rawText.trim();
    if (text.length < 2) return;

    const target = state.track;
    const targetClean = displayTitle(target.title, target.artist);

    if (freeTextMatchesTitle(text, target.title, target.artist)) {
      el.guessInput.value = "";
      el.guessSuggestions.innerHTML = "";
      state.guesses.unshift({
        status: "right",
        title: targetClean,
        artist: target.artist,
        label: `${targetClean} — ${target.artist}`,
        badge: "Trouvé",
        trackId: target.id,
      });
      markTrackSolved(target.id);
      revealAnswer();
      return;
    }

    const matches = getMatchingSuggestions(text);
    if (matches.length === 1 && !freeTextMatchesArtist(text, target.artist)) {
      submitTrackGuess(matches[0]);
      return;
    }

    if (freeTextMatchesArtist(text, target.artist)) {
      el.guessInput.value = "";
      el.guessSuggestions.innerHTML = "";
      state.guesses.unshift({
        status: "artist",
        title: text,
        artist: "",
        label: text,
        badge: "Bon artiste",
      });
      advanceStepOnWrongGuess();
      return;
    }

    el.guessInput.value = "";
    el.guessSuggestions.innerHTML = "";
    state.guesses.unshift({
      status: "wrong",
      title: text,
      artist: "",
      label: text,
      badge: "Autre morceau",
    });
    advanceStepOnWrongGuess();
  }

  // Admin / Catalogue mode (hidden by default to prevent spoilers)
  function setAdminOpen(open) {
    state.adminOpen = open;
    el.navAdmin.classList.toggle("hidden", !open);
    el.btnToggleAdmin.textContent = open ? "Masquer le catalogue" : "Ouvrir le catalogue";
    if (open) {
      switchTab("admin");
    } else {
      switchTab("play");
    }
  }

  function renderAdminList() {
    if (!state.adminOpen) return;
    const q = norm(el.adminSearch.value);
    const tokens = q ? q.split(" ").filter(Boolean) : [];
    const played = new Set(state.prefs.playedIds);

    const list = state.catalog
      .filter((t) => {
        if (state.adminFilter === "offline" && !state.cachedTrackIds.has(t.id)) return false;
        if (state.adminFilter === "unplayed" && played.has(t.id)) return false;
        if (tokens.length > 0) {
          const hay = norm(`${t.artist} ${t.title} ${t.year || ""} ${t.id}`);
          if (!tokens.every((tok) => hay.includes(tok))) return false;
        }
        return true;
      })
      .sort((a, b) => `${a.artist} ${a.title}`.localeCompare(`${b.artist} ${b.title}`, "fr"));

    el.adminCount.textContent = `${list.length} sur ${state.catalog.length} ${state.catalog.length > 1 ? "titres" : "titre"}`;
    el.adminList.innerHTML = "";

    list.forEach((t) => {
      const isCurrent = state.track && state.track.id === t.id;
      const isCached = state.cachedTrackIds.has(t.id);
      const dotClass = isCurrent ? "accent" : isCached ? "ok" : "";
      const metaParts = [
        t.year ? String(t.year) : null,
        `${t.steps.length} pistes`,
        isCached ? "Hors-ligne" : "NAS",
        `@${Math.round(t.start_sec)}s · ${t.duration}s`,
        `#${t.id}`,
      ].filter(Boolean);

      const card = document.createElement("div");
      card.className = `admin-item ${isCurrent ? "active-track" : ""}`;
      card.innerHTML = `
        <div class="admin-left">
          <span class="dot ${dotClass}" aria-hidden="true"></span>
          <div class="admin-info">
            <div class="admin-title">${escapeHtml(displayTitle(t.title, t.artist))}</div>
            <div class="admin-artist">${escapeHtml(t.artist)}</div>
            <div class="admin-meta mono-meta">
              <span>${escapeHtml(metaParts.join(" · "))}</span>
              ${t.quality_warning ? `<span class="admin-warn">Source sourde</span>` : ""}
            </div>
          </div>
        </div>
      `;
      const playBtn = document.createElement("button");
      playBtn.type = "button";
      playBtn.className = "btn btn-secondary admin-play-btn";
      playBtn.innerHTML = `${iconSvg("play")}<span>Écouter</span>`;
      playBtn.addEventListener("click", () => {
        startTrack(t, true);
        switchTab("play");
      });
      card.appendChild(playBtn);
      el.adminList.appendChild(card);
    });
  }

  // Offline pack downloader
  function showDownloadNotice(msg, ratio = 0) {
    el.dlWrap.classList.remove("hidden");
    setBarScale(el.dlFill, ratio);
    el.dlStatus.textContent = msg;
  }

  async function downloadPack(mode) {
    if (!("caches" in window)) {
      showDownloadNotice("Le stockage hors-ligne nécessite une connexion HTTPS ou localhost", 0);
      return;
    }
    if (!navigator.onLine) {
      showDownloadNotice("Connectez-vous au réseau local en Wi-Fi pour télécharger un pack", 0);
      return;
    }
    if (navigator.storage && navigator.storage.persist) {
      navigator.storage.persist().catch(() => {});
    }

    const played = new Set(state.prefs.playedIds);
    const activeArtists = state.prefs.artists;
    const uncached = state.catalog.filter((t) => !state.cachedTrackIds.has(t.id));
    uncached.sort((a, b) => {
      // Prioritize tracks matching active artist filter first when downloading a pack
      if (activeArtists.length > 0) {
        const aHit = trackMatchesSelectedArtists(a, activeArtists) ? 0 : 1;
        const bHit = trackMatchesSelectedArtists(b, activeArtists) ? 0 : 1;
        if (aHit !== bHit) return aHit - bHit;
      }
      return Number(played.has(a.id)) - Number(played.has(b.id)) || Math.random() - 0.5;
    });

    const targets = mode === "all" ? uncached : uncached.slice(0, Number(mode));
    if (targets.length === 0) {
      showDownloadNotice("Tout le catalogue est déjà disponible hors-ligne", 1);
      return;
    }

    const controller = new AbortController();
    state.dlAbort = controller;
    el.btnDlCancel.classList.remove("hidden");
    showDownloadNotice(`Préparation de ${targets.length} titres`, 0);

    const cache = await caches.open(AUDIO_CACHE);
    try {
      const catUrl = new URL(`${DATA_BASE}catalog.json`, window.location.href).href;
      const catRes = await fetch(catUrl, { cache: "no-store", signal: controller.signal });
      if (catRes.ok) await cache.put(catUrl, catRes);
    } catch {}

    let done = 0;
    for (const track of targets) {
      if (controller.signal.aborted) break;
      el.dlStatus.textContent = `Téléchargement ${done + 1} sur ${targets.length}`;
      const urls = trackUrls(track);
      try {
        await Promise.all(
          urls.map(async (u) => {
            if (await cache.match(u)) return;
            const resp = await fetch(u, { signal: controller.signal });
            if (resp.ok) await cache.put(u, resp);
          })
        );
        done += 1;
        setBarScale(el.dlFill, done / targets.length);
      } catch {
        if (controller.signal.aborted) break;
      }
    }

    state.dlAbort = null;
    el.btnDlCancel.classList.add("hidden");
    await refreshCachedIds();
    el.dlStatus.textContent = controller.signal.aborted
      ? `Interrompu (${done} ${done > 1 ? "titres ajoutés" : "titre ajouté"})`
      : `${done} ${done > 1 ? "nouveaux titres prêts" : "nouveau titre prêt"} hors-ligne`;
  }

  async function clearAudioCache() {
    if (!("caches" in window)) return;
    prefetchRunId += 1;
    await caches.delete(AUDIO_CACHE);
    await caches.delete(PREFETCH_CACHE);
    await refreshCachedIds();
    el.dlWrap.classList.add("hidden");
  }

  // Settings rendering
  function renderFilterPoolStat() {
    if (!el.filterPoolStat) return;
    const n = filteredPool().length;
    el.filterPoolStat.textContent = `${n} ${n > 1 ? "titres" : "titre"}`;
  }

  function isPresetActive(preset) {
    if (state.prefs.artists.length !== preset.artists.length) return false;
    const sel = new Set(state.prefs.artists.map(norm));
    return preset.artists.every((a) => sel.has(norm(a)));
  }

  function renderArtistSuggestions() {
    if (!el.artistSuggestions || !el.artistSearch) return;
    const q = norm(el.artistSearch.value);
    el.artistSuggestions.innerHTML = "";
    if (q.length < 2) return;

    const selectedNorm = new Set(state.prefs.artists.map(norm));
    const qWords = q.split(" ").filter(Boolean);
    const matches = catalogArtistIndex()
      .filter((a) => !selectedNorm.has(a.key) && qWords.every((w) => a.key.includes(w)))
      .slice(0, 8);

    matches.forEach((item) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "suggestion-item artist-suggest-row";
      btn.innerHTML = `
        <span class="suggestion-title">${escapeHtml(item.name)}</span>
        <span class="mono-meta">${item.count} ${item.count > 1 ? "titres" : "titre"}</span>
      `;
      btn.addEventListener("click", () => {
        if (!state.prefs.artists.some((x) => norm(x) === item.key)) {
          state.prefs.artists.push(item.name);
          state.filterDirty = true;
          savePrefs();
        }
        el.artistSearch.value = "";
        renderArtistFilter();
      });
      el.artistSuggestions.appendChild(btn);
    });
  }

  function renderArtistFilter() {
    if (!el.artistPresetChips || !el.artistSelectedChips) return;
    el.artistPresetChips.innerHTML = "";

    const allBtn = document.createElement("button");
    allBtn.type = "button";
    allBtn.className = `chip ${state.prefs.artists.length === 0 ? "active" : ""}`;
    allBtn.textContent = "Tous";
    allBtn.addEventListener("click", () => {
      state.prefs.artists = [];
      state.filterDirty = true;
      savePrefs();
      renderArtistFilter();
    });
    el.artistPresetChips.appendChild(allBtn);

    ARTIST_PRESETS.forEach((preset) => {
      const btn = document.createElement("button");
      btn.type = "button";
      const active = isPresetActive(preset);
      btn.className = `chip ${active ? "active" : ""}`;
      btn.textContent = preset.label;
      btn.addEventListener("click", () => {
        state.prefs.artists = active ? [] : [...preset.artists];
        state.filterDirty = true;
        savePrefs();
        renderArtistFilter();
      });
      el.artistPresetChips.appendChild(btn);
    });

    el.artistSelectedChips.innerHTML = "";
    state.prefs.artists.forEach((artistName) => {
      const chip = document.createElement("button");
      chip.type = "button";
      chip.className = "chip active chip-remove";
      chip.setAttribute("aria-label", `Retirer ${artistName}`);
      chip.innerHTML = `<span>${escapeHtml(artistName)}</span><span class="chip-x" aria-hidden="true">×</span>`;
      chip.addEventListener("click", () => {
        state.prefs.artists = state.prefs.artists.filter((x) => norm(x) !== norm(artistName));
        state.filterDirty = true;
        savePrefs();
        renderArtistFilter();
      });
      el.artistSelectedChips.appendChild(chip);
    });

    renderArtistSuggestions();
    renderFilterPoolStat();
  }

  function renderDecadeChips() {
    const set = new Set(state.catalog.map((t) => t.decade || "autre"));
    const decades = Array.from(set).sort();
    el.decadeChips.innerHTML = "";
    const allBtn = document.createElement("button");
    allBtn.type = "button";
    allBtn.className = `chip ${state.prefs.decades.length === 0 ? "active" : ""}`;
    allBtn.textContent = "Toutes";
    allBtn.addEventListener("click", () => {
      state.prefs.decades = [];
      state.filterDirty = true;
      savePrefs();
      renderDecadeChips();
      renderFilterPoolStat();
    });
    el.decadeChips.appendChild(allBtn);

    decades.forEach((dec) => {
      const btn = document.createElement("button");
      btn.type = "button";
      const active = state.prefs.decades.includes(dec);
      btn.className = `chip ${active ? "active" : ""}`;
      btn.textContent = dec === "autre" ? "Sans année" : dec;
      btn.addEventListener("click", () => {
        if (active) state.prefs.decades = state.prefs.decades.filter((d) => d !== dec);
        else state.prefs.decades.push(dec);
        state.filterDirty = true;
        savePrefs();
        renderDecadeChips();
        renderFilterPoolStat();
      });
      el.decadeChips.appendChild(btn);
    });
  }

  function renderPopularityChips() {
    if (!el.popularityChips) return;
    el.popularityChips.innerHTML = "";
    const allBtn = document.createElement("button");
    allBtn.type = "button";
    allBtn.className = `chip ${state.prefs.popularities.length === 0 ? "active" : ""}`;
    allBtn.textContent = "Toutes";
    allBtn.addEventListener("click", () => {
      state.prefs.popularities = [];
      state.filterDirty = true;
      savePrefs();
      renderPopularityChips();
      renderFilterPoolStat();
    });
    el.popularityChips.appendChild(allBtn);

    POPULARITY_TIERS.forEach(({ key, label }) => {
      const btn = document.createElement("button");
      btn.type = "button";
      const active = state.prefs.popularities.includes(key);
      btn.className = `chip ${active ? "active" : ""}`;
      btn.textContent = label;
      btn.addEventListener("click", () => {
        if (active) state.prefs.popularities = state.prefs.popularities.filter((x) => x !== key);
        else state.prefs.popularities.push(key);
        state.filterDirty = true;
        savePrefs();
        renderPopularityChips();
        renderFilterPoolStat();
      });
      el.popularityChips.appendChild(btn);
    });
  }

  function renderPlayers() {
    el.playersList.innerHTML = "";
    if (state.prefs.players.length === 0) {
      el.playersList.innerHTML = `<p class="card-note" style="margin:0;">Mode libre sans classement</p>`;
      return;
    }
    const sorted = [...state.prefs.players].sort((a, b) => b.score - a.score);
    sorted.forEach((p, idx) => {
      const row = document.createElement("div");
      row.className = "player-row";
      row.innerHTML = `
        <span class="player-rank">${pad2(idx + 1)}</span>
        <span class="player-name">${escapeHtml(p.name)}</span>
        <span class="player-score">${p.score} ${p.score > 1 ? "pts" : "pt"}</span>
      `;
      const del = document.createElement("button");
      del.type = "button";
      del.className = "icon-btn";
      del.setAttribute("aria-label", `Retirer ${p.name}`);
      del.innerHTML = iconSvg("x");
      del.addEventListener("click", () => {
        state.prefs.players = state.prefs.players.filter((x) => x !== p);
        savePrefs();
        renderPlayers();
        if (state.revealed) renderAwardButtons();
        scheduleBroadcast();
      });
      row.appendChild(del);
      el.playersList.appendChild(row);
    });
  }

  function renderHistoryStat() {
    el.historyStat.textContent = `${state.prefs.playedIds.length} / ${state.catalog.length}`;
  }

  function renderSettings() {
    if (el.optClueYear) el.optClueYear.checked = state.prefs.showYear;
    if (el.optCluePopularity) el.optCluePopularity.checked = state.prefs.showPopularity;
    if (el.optClueArtistRank) el.optClueArtistRank.checked = state.prefs.showArtistRank;
    if (el.optClueSnep) el.optClueSnep.checked = state.prefs.showSnep;
    el.optSeamless.checked = state.prefs.seamless;
    el.optOfflineOnly.checked = state.prefs.offlineOnly;
    el.optGuessBar.checked = state.prefs.showGuessBar;
    el.minStepsChips.querySelectorAll(".chip").forEach((btn) => {
      btn.classList.toggle("active", Number(btn.dataset.min) === state.prefs.minSteps);
    });
    renderPlayers();
    renderHistoryStat();
    renderFilterPoolStat();
  }

  function escapeHtml(s) {
    return String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  }

  // Event wiring
  document.querySelectorAll(".nav-btn").forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.dataset.tab));
  });

  el.btnPlay.addEventListener("click", togglePlay);
  el.btnAddStep.addEventListener("click", addInstrument);
  el.btnReveal.addEventListener("click", revealAnswer);
  if (el.btnPrevTrack) el.btnPrevTrack.addEventListener("click", goPrevTrack);
  el.btnNextTrack.addEventListener("click", pickNextTrack);
  if (el.btnOpenGuess) el.btnOpenGuess.addEventListener("click", () => setGuessSheetOpen(true));
  if (el.btnCloseGuess) el.btnCloseGuess.addEventListener("click", () => setGuessSheetOpen(false));
  if (el.guessBackdrop) el.guessBackdrop.addEventListener("click", () => setGuessSheetOpen(false));
  window.addEventListener("keydown", (e) => {
    if (e.key === "Escape") setGuessSheetOpen(false);
  });
  $("btn-reload-cat").addEventListener("click", loadCatalog);
  $("btn-sync-cat").addEventListener("click", loadCatalog);

  el.progressBar.addEventListener("click", (e) => {
    if (!state.track) return;
    const rect = el.progressBar.getBoundingClientRect();
    const frac = Math.max(0, Math.min(1, (e.clientX - rect.left) / rect.width));
    const dur = activeLoopDur || state.track.duration || 16;
    seekTo(frac * dur);
  });

  el.progressBar.addEventListener("keydown", (e) => {
    if (!state.track) return;
    const dur = activeLoopDur || state.track.duration || 16;
    const pos = currentPlaybackOffset();
    if (e.key === "ArrowRight") { e.preventDefault(); seekTo(pos + 2); }
    else if (e.key === "ArrowLeft") { e.preventDefault(); seekTo(pos - 2); }
    else if (e.key === "Home") { e.preventDefault(); seekTo(0); }
    else if (e.key === "End") { e.preventDefault(); seekTo(dur - 0.5); }
  });

  el.guessInput.addEventListener("input", onGuessInput);
  el.guessForm.addEventListener("submit", (e) => {
    e.preventDefault();
    submitFreeTextGuess(el.guessInput.value);
  });

  el.btnToggleAdmin.addEventListener("click", () => setAdminOpen(!state.adminOpen));
  el.btnLockAdmin.addEventListener("click", () => setAdminOpen(false));
  el.adminSearch.addEventListener("input", renderAdminList);
  document.querySelectorAll("[data-admin-filter]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.adminFilter = btn.dataset.adminFilter;
      document.querySelectorAll("[data-admin-filter]").forEach((b) => b.classList.toggle("active", b === btn));
      renderAdminList();
    });
  });

  document.querySelectorAll(".btn-dl-pack").forEach((btn) => {
    btn.addEventListener("click", () => downloadPack(btn.dataset.pack));
  });
  el.btnDlCancel.addEventListener("click", () => {
    if (state.dlAbort) state.dlAbort.abort();
  });

  wireGuardedAction($("btn-clear-cache"), "Confirmer la suppression", clearAudioCache);
  wireGuardedAction($("btn-reset-scores"), "Confirmer", () => {
    state.prefs.players.forEach((p) => (p.score = 0));
    savePrefs();
    renderPlayers();
    scheduleBroadcast();
  });
  wireGuardedAction($("btn-reset-history"), "Confirmer la réinitialisation", () => {
    state.prefs.playedIds = [];
    savePrefs();
    renderHistoryStat();
  });

  if (el.artistSearch) {
    el.artistSearch.addEventListener("input", renderArtistSuggestions);
  }

  el.minStepsChips.querySelectorAll(".chip").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.prefs.minSteps = Number(btn.dataset.min);
      state.filterDirty = true;
      savePrefs();
      renderSettings();
    });
  });

  const bindClueToggle = (inputEl, prefKey) => {
    if (!inputEl) return;
    inputEl.addEventListener("change", () => {
      state.prefs[prefKey] = inputEl.checked;
      savePrefs();
      renderRound();
      scheduleBroadcast();
    });
  };
  bindClueToggle(el.optClueYear, "showYear");
  bindClueToggle(el.optCluePopularity, "showPopularity");
  bindClueToggle(el.optClueArtistRank, "showArtistRank");
  bindClueToggle(el.optClueSnep, "showSnep");

  el.optSeamless.addEventListener("change", () => {
    state.prefs.seamless = el.optSeamless.checked;
    savePrefs();
  });
  el.optOfflineOnly.addEventListener("change", () => {
    state.prefs.offlineOnly = el.optOfflineOnly.checked;
    savePrefs();
  });
  el.optGuessBar.addEventListener("change", () => {
    state.prefs.showGuessBar = el.optGuessBar.checked;
    savePrefs();
    renderRound();
  });

  el.playerForm.addEventListener("submit", (e) => {
    e.preventDefault();
    const name = el.playerName.value.trim();
    if (!name) return;
    state.prefs.players.push({ name, score: 0 });
    el.playerName.value = "";
    savePrefs();
    renderPlayers();
    if (state.revealed) renderAwardButtons();
    scheduleBroadcast();
  });

  // Live broadcast to /view (strictly anti-spoiler before reveal)
  let broadcastTimer = 0;

  function buildLivePayload() {
    const players = [...state.prefs.players]
      .sort((a, b) => b.score - a.score)
      .map((p) => ({ name: p.name, score: p.score }));
    if (!state.track) {
      return { active: false, players };
    }
    const t = state.track;
    const totalSteps = t.steps.length;
    const steps = t.steps.map((s, idx) => {
      const unlocked = idx <= state.unlockedStep || state.revealed;
      return {
        unlocked,
        current: state.playingStep === idx,
        instrument: unlocked ? s.instrument : null,
        label: unlocked ? s.label : `Piste ${idx + 1}`,
      };
    });
    const rawDur = Number(activeLoopDur || t.duration || 16);
    const safeDur = Number.isFinite(rawDur) && rawDur > 0 ? rawDur : 16;
    const rawPos = Number(currentPlaybackOffset());
    const safePos = Number.isFinite(rawPos) && rawPos >= 0 ? rawPos : 0;
    const payload = {
      active: true,
      round: state.round,
      year: (state.prefs.showYear || state.revealed) ? (t.year || null) : null,
      clues: activeCluesForTrack(t),
      duration: Number(safeDur.toFixed(2)),
      playbackPos: Number(safePos.toFixed(2)),
      isPlaying: state.isPlaying,
      unlockedStep: state.unlockedStep,
      playingStep: state.playingStep,
      totalSteps,
      steps,
      revealed: state.revealed,
      guesses: state.guesses.slice(0, 6).map((g) => ({
        status: g.status,
        title: g.title || g.label,
        artist: g.artist || "",
        label: g.label,
        badge: g.badge,
      })),
      players,
      awarded: state.awardedThisRound,
    };
    if (state.revealed) {
      payload.reveal = {
        artist: t.artist,
        title: displayTitle(t.title, t.artist),
        year: t.year || null,
        bpm: t.bpm || null,
      };
    }
    return payload;
  }

  function renderViewerCount(count) {
    if (!el.badgeViewers || !el.sepViewers) return;
    if (count > 0) {
      el.badgeViewers.textContent = `${count} ${count > 1 ? "écrans" : "écran"}`;
      el.badgeViewers.classList.remove("hidden");
      el.sepViewers.classList.remove("hidden");
    } else {
      el.badgeViewers.classList.add("hidden");
      el.sepViewers.classList.add("hidden");
    }
  }

  async function pushLiveState() {
    let ctrl = null;
    let timer = 0;
    try {
      const body = JSON.stringify(buildLivePayload());
      if (typeof AbortController !== "undefined") {
        ctrl = new AbortController();
        timer = setTimeout(() => ctrl.abort(), 4500);
      }
      const res = await fetch(LIVE_API, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body,
        keepalive: true,
        signal: ctrl ? ctrl.signal : undefined,
      });
      if (!res.ok) return;
      const data = await res.json();
      if (data && typeof data.viewers === "number") {
        renderViewerCount(data.viewers);
      }
    } catch {
      // Silently ignored when running offline or on a static-only server
    } finally {
      if (timer) clearTimeout(timer);
    }
  }

  function scheduleBroadcast() {
    if (broadcastTimer) return;
    broadcastTimer = setTimeout(() => {
      broadcastTimer = 0;
      pushLiveState();
    }, 35);
  }

  setInterval(() => {
    if (state.track && !document.hidden) pushLiveState();
  }, 15000);

  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && state.track) scheduleBroadcast();
  });

  window.addEventListener("online", () => {
    updateNetworkBadge();
    scheduleBroadcast();
    schedulePrefetch();
  });
  window.addEventListener("offline", updateNetworkBadge);

  if ("serviceWorker" in navigator) {
    navigator.serviceWorker.register("/sw.js").catch(() => {});
  }

  updateNetworkBadge();
  loadCatalog();
})();
