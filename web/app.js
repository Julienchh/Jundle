(() => {
  "use strict";

  const AUDIO_CACHE = "bandle-audio-v10";
  const STORAGE_KEY = "bandle-fr-state-v1";
  const DATA_BASE = "./data/";

  const INST_ICONS = {
    drums: "🥁",
    bass: "🎸",
    other: "🎶",
    guitar: "🎸",
    piano: "🎹",
    keys_guitar: "🎹",
    vocals: "🎤",
  };

  const defaultPrefs = {
    seamless: true,
    offlineOnly: false,
    showGuessBar: true,
    decades: [],
    minSteps: 0,
    playedIds: [],
    players: [],
  };

  const state = {
    catalog: [],
    cachedTrackIds: new Set(),
    prefs: loadPrefs(),
    round: 0,
    track: null,
    unlockedStep: 0,   // highest unlocked index (0-based)
    playingStep: 0,    // currently active audio index (or "reveal")
    revealed: false,
    guesses: [],       // [{ status: 'right'|'artist'|'wrong', label, badge, trackId? }]
    awardedThisRound: false,
    isPlaying: false,
    adminOpen: false,
    adminFilter: "all",
    dlAbort: null,
  };

  // Gapless Web Audio API engine (0ms loop splice + sample-exact crossfade between steps)
  let audioCtx = null;
  let activeSource = null;
  let activeGain = null;
  let activeUrl = "";
  let activeLoopDur = 16;
  let playOriginCtxTime = 0;
  let pausedOffset = 0;
  let playToken = 0;
  let rafId = 0;
  const bufferCache = new Map(); // url -> Promise<AudioBuffer>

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
    new Uint8Array(buf, 44).fill(128); // 8-bit unsigned PCM silence
    const a = new Audio(URL.createObjectURL(new Blob([buf], { type: "audio/wav" })));
    a.loop = true;
    a.volume = 0.01;
    return a;
  })();

  function ensureAudioCtx() {
    if (!audioCtx) {
      const Ctx = window.AudioContext || window.webkitAudioContext;
      audioCtx = new Ctx();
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
    if (!state.isPlaying || !audioCtx || activeLoopDur <= 0) return pausedOffset;
    const raw = audioCtx.currentTime - playOriginCtxTime;
    return ((raw % activeLoopDur) + activeLoopDur) % activeLoopDur;
  }

  function tickProgress() {
    if (!state.isPlaying) {
      rafId = 0;
      return;
    }
    const pos = currentPlaybackOffset();
    const dur = activeLoopDur || (state.track ? state.track.duration : 16);
    const pct = dur > 0 ? Math.min(100, (pos / dur) * 100) : 0;
    el.progressFill.style.width = `${pct}%`;
    el.timeNow.textContent = fmtTime(pos);
    el.timeTotal.textContent = fmtTime(dur);
    rafId = requestAnimationFrame(tickProgress);
  }

  function fadeOutAndStop(src, gain, fadeSec = 0.025) {
    if (!src) return;
    try {
      if (gain && audioCtx) {
        const now = audioCtx.currentTime;
        gain.gain.cancelScheduledValues(now);
        gain.gain.setValueAtTime(Math.max(0.0001, gain.gain.value), now);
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
    if (token !== playToken) return;
    if (ctx.state === "suspended") {
      try { await ctx.resume(); } catch {}
    }
    if (token !== playToken) return;

    // Padded cyclic AAC loop points: loop strictly inside [loop_start .. loop_start + duration]
    // MP4 edit list already aligns sample 0 -> use exact loop_start so Beat 1's transient is never clipped!
    const targetDur = state.track && state.track.duration ? state.track.duration : buf.duration;
    const loopMargin = state.track && state.track.loop_start ? state.track.loop_start : 0;
    const loopStart = loopMargin > 0 ? Math.min(Math.max(0, buf.duration - targetDur), loopMargin) : 0;
    const loopDur = Math.min(buf.duration - loopStart, targetDur > 1 ? targetDur : buf.duration);
    const loopEnd = loopStart + loopDur;

    // Re-sample live position right before swap if seamlessly switching while playing
    const liveOffset = offsetSec === "live" ? currentPlaybackOffset() : offsetSec;
    const safeOffset = loopDur > 0 ? ((liveOffset % loopDur) + loopDur) % loopDur : 0;

    const now = ctx.currentTime;
    const src = ctx.createBufferSource();
    const gain = ctx.createGain();
    src.buffer = buf;
    src.loop = true;
    src.loopStart = loopStart;
    src.loopEnd = loopEnd;
    gain.gain.setValueAtTime(fadeSec > 0 ? 0.0001 : 1.0, now);
    if (fadeSec > 0) gain.gain.linearRampToValueAtTime(1.0, now + fadeSec);
    src.connect(gain);
    gain.connect(ctx.destination);
    src.start(now, loopStart + safeOffset);

    const prevSrc = activeSource;
    const prevGain = activeGain;
    activeSource = src;
    activeGain = gain;
    activeLoopDur = loopDur;
    playOriginCtxTime = now - safeOffset;
    pausedOffset = safeOffset;
    state.isPlaying = true;
    fadeOutAndStop(prevSrc, prevGain, fadeSec);

    keepAliveAudio.play().catch(() => {});
    if ("mediaSession" in navigator) navigator.mediaSession.playbackState = "playing";
    renderPlayButton();
    if (!rafId) rafId = requestAnimationFrame(tickProgress);
  }

  function loadPrefs() {
    try {
      const saved = JSON.parse(localStorage.getItem(STORAGE_KEY) || "{}");
      return { ...defaultPrefs, ...saved };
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
    emptyCatalog: $("empty-catalog"),
    emptyMsg: $("empty-msg"),
    gameArea: $("game-area"),
    roundLabel: $("round-label"),
    trackYearPill: $("track-year-pill"),
    trackSourcePill: $("track-source-pill"),
    stepsGrid: $("steps-grid"),
    progressBar: $("progress-bar"),
    progressFill: $("progress-fill"),
    timeNow: $("time-now"),
    timeTotal: $("time-total"),
    stepCaption: $("step-caption"),
    revealCard: $("reveal-card"),
    revealArtist: $("reveal-artist"),
    revealTitle: $("reveal-title"),
    revealMeta: $("reveal-meta"),
    awardBox: $("award-box"),
    guessCard: $("guess-card"),
    guessForm: $("guess-form"),
    guessInput: $("guess-input"),
    guessSuggestions: $("guess-suggestions"),
    guessHistory: $("guess-history"),
    btnPlay: $("btn-play"),
    btnAddStep: $("btn-add-step"),
    btnReveal: $("btn-reveal"),
    btnNextTrack: $("btn-next-track"),
    statTotal: $("stat-total"),
    statCached: $("stat-cached"),
    dlWrap: $("dl-progress-wrap"),
    dlFill: $("dl-progress-fill"),
    dlStatus: $("dl-status"),
    btnDlCancel: $("btn-dl-cancel"),
    decadeChips: $("decade-chips"),
    minStepsChips: $("min-steps-chips"),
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
      .split(/\s*(?:&|,|\/|\bfeat\.?\b|\bft\.?\b|\bet\b)\s*/i)
      .map(norm)
      .filter((s) => s.length >= 1);
  }

  function artistsMatch(artistA, artistB) {
    const a = splitArtists(artistA);
    const b = splitArtists(artistB);
    return a.some((x) => b.includes(x));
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

  function freeTextMatchesTitle(query, targetTitle) {
    const q = norm(query);
    const t = norm(targetTitle);
    if (q.length < 3 || !t) return false;
    return q === t || (t.length >= 6 && q.includes(t));
  }

  function fmtTime(sec) {
    if (!Number.isFinite(sec) || sec < 0) return "0:00";
    const s = Math.floor(sec);
    return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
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

  function switchTab(tab) {
    document.querySelectorAll(".nav-btn").forEach((b) => b.classList.toggle("active", b.dataset.tab === tab));
    document.querySelectorAll(".view").forEach((v) => v.classList.toggle("active", v.id === `view-${tab}`));
    if (tab === "admin") renderAdminList();
  }

  function updateNetworkBadge() {
    const online = navigator.onLine;
    el.badgeNet.textContent = online ? "En ligne" : "Hors-ligne";
    el.badgeNet.className = `pill ${online ? "ok" : "warn"}`;
  }

  async function refreshCachedIds() {
    state.cachedTrackIds.clear();
    if (!("caches" in window)) return;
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
    el.badgeCache.textContent = `${state.cachedTrackIds.size} hors-ligne`;
    el.statTotal.textContent = String(state.catalog.length);
    el.statCached.textContent = String(state.cachedTrackIds.size);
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
    renderDecadeChips();
    renderSettings();
    if (state.catalog.length === 0) {
      el.emptyCatalog.classList.remove("hidden");
      el.gameArea.classList.add("hidden");
      el.emptyMsg.textContent = navigator.onLine
        ? "Catalogue vide. Lancez pipeline.py puis copiez web/data dans votre dossier data/ du NAS."
        : "Vous êtes hors-ligne et aucun pack n'a encore été téléchargé.";
    } else {
      el.emptyCatalog.classList.add("hidden");
      el.gameArea.classList.remove("hidden");
      if (!state.track) pickNextTrack();
    }
  }

  function filteredPool() {
    const mustOffline = !navigator.onLine || state.prefs.offlineOnly;
    return state.catalog.filter((t) => {
      if (mustOffline && !state.cachedTrackIds.has(t.id)) return false;
      if (state.prefs.minSteps > 0 && t.steps.length < state.prefs.minSteps) return false;
      if (state.prefs.decades.length > 0 && !state.prefs.decades.includes(t.decade || "autre")) return false;
      return true;
    });
  }

  function startTrack(chosen, autoplay = false) {
    stopAudio();
    el.emptyCatalog.classList.add("hidden");
    el.gameArea.classList.remove("hidden");

    if (!state.prefs.playedIds.includes(chosen.id)) {
      state.prefs.playedIds.push(chosen.id);
      savePrefs();
    }

    state.round += 1;
    state.track = chosen;
    state.unlockedStep = 0;
    state.playingStep = 0;
    state.revealed = false;
    state.guesses = [];
    state.awardedThisRound = false;

    el.guessInput.value = "";
    el.guessSuggestions.innerHTML = "";

    bufferCache.clear();
    pausedOffset = 0;
    activeLoopDur = chosen.duration || 16;
    activeUrl = stepUrl(chosen, 0);

    if (autoplay) {
      playUrlAt(activeUrl, 0, 0.015);
    } else if (audioCtx) {
      loadBuffer(activeUrl).catch(() => {});
    }
    preloadNext();
    renderRound();
    updateMediaSession();
    renderHistoryStat();
    if (state.adminOpen) renderAdminList();
  }

  function pickNextTrack() {
    stopAudio();
    const pool = filteredPool();
    if (pool.length === 0) {
      el.emptyCatalog.classList.remove("hidden");
      el.gameArea.classList.add("hidden");
      el.emptyMsg.textContent = !navigator.onLine
        ? "Aucun titre hors-ligne ne correspond à vos filtres."
        : "Aucun titre ne correspond aux filtres sélectionnés.";
      return;
    }

    const played = new Set(state.prefs.playedIds);
    let candidates = pool.filter((t) => !played.has(t.id));
    if (candidates.length === 0) {
      const poolIds = new Set(pool.map((t) => t.id));
      state.prefs.playedIds = state.prefs.playedIds.filter((id) => !poolIds.has(id));
      savePrefs();
      candidates = pool;
    }

    const chosen = candidates[Math.floor(Math.random() * candidates.length)];
    startTrack(chosen, false);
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
    if (!state.isPlaying) return;
    pausedOffset = currentPlaybackOffset();
    playToken += 1;
    fadeOutAndStop(activeSource, activeGain, 0.015);
    activeSource = null;
    activeGain = null;
    state.isPlaying = false;
    keepAliveAudio.pause();
    if ("mediaSession" in navigator) navigator.mediaSession.playbackState = "paused";
    if (rafId) {
      cancelAnimationFrame(rafId);
      rafId = 0;
    }
    renderPlayButton();
  }

  function stopAudio() {
    playToken += 1;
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
    el.progressFill.style.width = "0%";
    el.timeNow.textContent = "0:00";
    renderPlayButton();
  }

  function togglePlay() {
    if (!state.track) return;
    if (state.isPlaying) {
      pauseAudio();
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
  }

  function advanceStepOnWrongGuess() {
    if (!state.track || state.revealed) return;
    // Automatically reveal the next instrument if one remains; on the last step, stay open for another try or manual reveal.
    if (state.unlockedStep + 1 < state.track.steps.length) {
      state.unlockedStep += 1;
      state.playingStep = state.unlockedStep;
      switchAudioTo(stepUrl(state.track, state.playingStep), true);
      preloadNext();
      updateMediaSession();
    }
    renderRound();
  }

  function selectStep(index) {
    if (!state.track || index > state.unlockedStep) return;
    state.playingStep = index;
    switchAudioTo(stepUrl(state.track, index), true);
    renderRound();
  }

  function revealAnswer() {
    if (!state.track) return;
    state.revealed = true;
    state.unlockedStep = state.track.steps.length - 1;
    state.playingStep = "reveal";
    switchAudioTo(stepUrl(state.track, "reveal"), true);
    renderRound();
    updateMediaSession();
  }

  function updateMediaSession() {
    if (!("mediaSession" in navigator) || !state.track) return;
    // Anti-spoiler: never expose real song title on Bluetooth / car dashboard before reveal!
    if (state.revealed) {
      navigator.mediaSession.metadata = new MediaMetadata({
        title: state.track.title,
        artist: state.track.artist,
        album: state.track.year ? `Bandle FR (${state.track.year})` : "Bandle FR",
      });
    } else {
      navigator.mediaSession.metadata = new MediaMetadata({
        title: `Bandle FR — Manche #${state.round}`,
        artist: "Devinez le morceau !",
        album: `Étape ${state.unlockedStep + 1} / ${state.track.steps.length}`,
      });
    }
    navigator.mediaSession.setActionHandler("play", () => { if (!state.isPlaying) togglePlay(); });
    navigator.mediaSession.setActionHandler("pause", () => pauseAudio());
    navigator.mediaSession.setActionHandler("nexttrack", () => {
      if (state.revealed) pickNextTrack();
      else addInstrument();
    });
  }

  function updateTrackSourcePill() {
    const cached = state.track && state.cachedTrackIds.has(state.track.id);
    el.trackSourcePill.textContent = cached ? "⚡ Hors-ligne" : "🌐 NAS";
    el.trackSourcePill.className = `pill ${cached ? "ok" : "accent"}`;
  }

  function renderPlayButton() {
    el.btnPlay.textContent = state.isPlaying ? "⏸ PAUSE" : "▶ ÉCOUTER";
    el.btnPlay.classList.toggle("playing", state.isPlaying);
  }

  function renderGuessHistory() {
    el.guessHistory.innerHTML = "";
    state.guesses.forEach((g) => {
      const row = document.createElement("div");
      row.className = `guess-row ${g.status}`;
      row.innerHTML = `<span>${escapeHtml(g.label)}</span><span class="guess-badge">${escapeHtml(g.badge)}</span>`;
      el.guessHistory.appendChild(row);
    });
  }

  function renderRound() {
    if (!state.track) return;
    const t = state.track;
    el.roundLabel.textContent = `Manche #${state.round}`;
    el.timeTotal.textContent = fmtTime(t.duration);
    if (t.year) {
      el.trackYearPill.textContent = `📅 ${t.year}`;
      el.trackYearPill.classList.remove("hidden");
    } else {
      el.trackYearPill.classList.add("hidden");
    }
    updateTrackSourcePill();

    // Steps grid
    el.stepsGrid.innerHTML = "";
    t.steps.forEach((step, idx) => {
      const unlocked = idx <= state.unlockedStep || state.revealed;
      const current = state.playingStep === idx;
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = `step-chip ${unlocked ? "unlocked" : "locked"} ${current ? "current" : ""}`;
      btn.disabled = !unlocked;
      btn.innerHTML = unlocked
        ? `<span class="ico">${INST_ICONS[step.instrument] || "🎵"}</span><span>${escapeHtml(step.label)}</span>`
        : `<span class="ico">🔒</span><span>Étape ${idx + 1}</span>`;
      if (unlocked) btn.addEventListener("click", () => selectStep(idx));
      el.stepsGrid.appendChild(btn);
    });

    if (state.playingStep === "reveal") {
      el.stepCaption.textContent = "Extrait original complet";
    } else {
      const cur = t.steps[state.playingStep];
      el.stepCaption.textContent = `Étape ${state.playingStep + 1}/${t.steps.length} — ${cur.label}`;
    }

    const hasMore = !state.revealed && state.unlockedStep + 1 < t.steps.length;
    el.btnAddStep.disabled = state.revealed;
    el.btnAddStep.textContent = hasMore
      ? `➕ INSTRUMENT SUIVANT (${state.unlockedStep + 2}/${t.steps.length})`
      : state.revealed
      ? "✅ TOUS LES INSTRUMENTS RÉVÉLÉS"
      : "🎉 DERNIER PALIER — RÉVÉLER";
    el.btnReveal.disabled = state.revealed;

    if (state.revealed) {
      el.revealArtist.textContent = t.artist;
      el.revealTitle.textContent = t.title;
      el.revealMeta.textContent = [t.year, t.bpm ? `${t.bpm} BPM` : null, `${t.steps.length} instruments`]
        .filter(Boolean)
        .join(" • ");
      el.revealCard.classList.remove("hidden");
      renderAwardButtons();
    } else {
      el.revealCard.classList.add("hidden");
    }

    // Search/guess bar: visible when enabled (and stays visible post-reveal if guesses were made so history stays readable)
    const showGuessCard = state.prefs.showGuessBar && (!state.revealed || state.guesses.length > 0);
    el.guessCard.classList.toggle("hidden", !showGuessCard);
    el.guessForm.classList.toggle("hidden", state.revealed);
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
      el.awardBox.innerHTML = `<span class="pill ok">Points attribués !</span>`;
      return;
    }
    const pts = potentialPoints();
    el.awardBox.innerHTML = "";
    state.prefs.players.forEach((p, idx) => {
      const b = document.createElement("button");
      b.type = "button";
      b.className = "award-btn";
      b.textContent = `+${pts} pt ${p.name}`;
      b.addEventListener("click", () => {
        state.prefs.players[idx].score += pts;
        state.awardedThisRound = true;
        savePrefs();
        renderPlayers();
        renderAwardButtons();
      });
      el.awardBox.appendChild(b);
    });
  }

  // Smart search & Bandle-style feedback (Exact match / Right artist wrong title / Wrong)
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
      btn.innerHTML = `<span><strong>${escapeHtml(m.title)}</strong></span><span class="suggestion-artist">${escapeHtml(m.artist)}</span>`;
      btn.addEventListener("click", () => submitTrackGuess(m));
      el.guessSuggestions.appendChild(btn);
    });
  }

  function submitTrackGuess(chosen) {
    if (!state.track || state.revealed) return;
    el.guessSuggestions.innerHTML = "";
    el.guessInput.value = "";

    const target = state.track;
    const label = `${chosen.artist} — ${chosen.title}`;

    if (chosen.id === target.id) {
      state.guesses.unshift({ status: "right", label: `✅ ${label}`, badge: "Gagné !", trackId: chosen.id });
      revealAnswer();
      return;
    }

    if (artistsMatch(chosen.artist, target.artist)) {
      state.guesses.unshift({
        status: "artist",
        label: `🟨 ${label}`,
        badge: "Bon artiste, mauvais titre !",
        trackId: chosen.id,
      });
      advanceStepOnWrongGuess();
      return;
    }

    let badge = "Raté";
    if (chosen.year && target.year && chosen.year !== target.year) {
      badge = target.year > chosen.year ? `Plus récent (> ${chosen.year})` : `Plus ancien (< ${chosen.year})`;
    }
    state.guesses.unshift({ status: "wrong", label: `❌ ${label}`, badge, trackId: chosen.id });
    advanceStepOnWrongGuess();
  }

  function submitFreeTextGuess(rawText) {
    if (!state.track || state.revealed) return;
    const text = rawText.trim();
    if (text.length < 2) return;

    const target = state.track;

    // 1. Exact title match in free text -> Win!
    if (freeTextMatchesTitle(text, target.title)) {
      el.guessInput.value = "";
      el.guessSuggestions.innerHTML = "";
      state.guesses.unshift({
        status: "right",
        label: `✅ ${target.artist} — ${target.title}`,
        badge: "Gagné !",
        trackId: target.id,
      });
      revealAnswer();
      return;
    }

    // 2. If exactly one catalog track matches the search, submit it cleanly
    const matches = getMatchingSuggestions(text);
    if (matches.length === 1 && !freeTextMatchesArtist(text, target.artist)) {
      submitTrackGuess(matches[0]);
      return;
    }

    // 3. User typed the right artist directly (e.g. "Goldman" or "Cabrel") -> Yellow feedback!
    if (freeTextMatchesArtist(text, target.artist)) {
      el.guessInput.value = "";
      el.guessSuggestions.innerHTML = "";
      state.guesses.unshift({
        status: "artist",
        label: `🟨 ${text}`,
        badge: "Bon artiste ! Quel titre ?",
      });
      advanceStepOnWrongGuess();
      return;
    }

    // 4. Otherwise record as wrong guess and unlock next instrument
    el.guessInput.value = "";
    el.guessSuggestions.innerHTML = "";
    state.guesses.unshift({
      status: "wrong",
      label: `❌ ${text}`,
      badge: "Pas le bon artiste ni titre",
    });
    advanceStepOnWrongGuess();
  }

  // Admin mode (manual track picker, locked by default to prevent spoilers)
  function setAdminOpen(open) {
    state.adminOpen = open;
    el.navAdmin.classList.toggle("hidden", !open);
    el.btnToggleAdmin.textContent = open ? "🔒 Fermer le Mode Admin" : "🔓 Ouvrir le Mode Admin";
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

    el.adminCount.textContent = `${list.length} / ${state.catalog.length} titre(s)`;
    el.adminList.innerHTML = "";

    list.forEach((t) => {
      const isCurrent = state.track && state.track.id === t.id;
      const isCached = state.cachedTrackIds.has(t.id);
      const icons = t.steps.map((s) => INST_ICONS[s.instrument] || "🎵").join("");

      const card = document.createElement("div");
      card.className = `admin-item ${isCurrent ? "active-track" : ""}`;
      card.innerHTML = `
        <div class="admin-info">
          <div class="admin-title">${escapeHtml(t.title)}</div>
          <div class="admin-artist">${escapeHtml(t.artist)}</div>
          <div class="admin-meta">
            <span>${icons} (${t.steps.length})</span>
            <span>${isCached ? "⚡ Hors-ligne" : "🌐 NAS"}</span>
            <span>@${Math.round(t.start_sec)}s • ${t.duration}s</span>
            <span>#${escapeHtml(t.id)}</span>
            ${t.quality_warning ? `<span style="color:#fde68a;">⚠️ Source sourde</span>` : ""}
          </div>
        </div>
      `;
      const playBtn = document.createElement("button");
      playBtn.type = "button";
      playBtn.className = "btn admin-play-btn";
      playBtn.textContent = "▶ Jouer";
      playBtn.addEventListener("click", () => {
        startTrack(t, true);
        switchTab("play");
      });
      card.appendChild(playBtn);
      el.adminList.appendChild(card);
    });
  }

  // Offline pack downloader
  async function downloadPack(mode) {
    if (!("caches" in window)) {
      alert("Le mode hors-ligne nécessite HTTPS (Tailscale Serve / localhost).");
      return;
    }
    if (!navigator.onLine) {
      alert("Connectez-vous au NAS en Wi-Fi pour télécharger des morceaux.");
      return;
    }
    if (navigator.storage && navigator.storage.persist) {
      navigator.storage.persist().catch(() => {});
    }

    const played = new Set(state.prefs.playedIds);
    const uncached = state.catalog.filter((t) => !state.cachedTrackIds.has(t.id));
    uncached.sort((a, b) => Number(played.has(a.id)) - Number(played.has(b.id)) || Math.random() - 0.5);

    const targets = mode === "all" ? uncached : uncached.slice(0, Number(mode));
    if (targets.length === 0) {
      el.dlWrap.classList.remove("hidden");
      el.dlFill.style.width = "100%";
      el.dlStatus.textContent = "Tout le catalogue est déjà en cache !";
      return;
    }

    const controller = new AbortController();
    state.dlAbort = controller;
    el.dlWrap.classList.remove("hidden");
    el.dlFill.style.width = "0%";

    const cache = await caches.open(AUDIO_CACHE);
    try {
      const catUrl = new URL(`${DATA_BASE}catalog.json`, window.location.href).href;
      const catRes = await fetch(catUrl, { cache: "no-store", signal: controller.signal });
      if (catRes.ok) await cache.put(catUrl, catRes);
    } catch {}

    let done = 0;
    for (const track of targets) {
      if (controller.signal.aborted) break;
      el.dlStatus.textContent = `Téléchargement ${done + 1} / ${targets.length}…`;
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
        el.dlFill.style.width = `${Math.round((done / targets.length) * 100)}%`;
      } catch {
        if (controller.signal.aborted) break;
      }
    }

    state.dlAbort = null;
    await refreshCachedIds();
    el.dlStatus.textContent = controller.signal.aborted
      ? `Annulé (${done} titre(s) ajoutés).`
      : `Terminé ! ${done} nouveau(x) titre(s) prêt(s) hors-ligne.`;
  }

  async function clearAudioCache() {
    if (!("caches" in window)) return;
    await caches.delete(AUDIO_CACHE);
    await refreshCachedIds();
    el.dlWrap.classList.add("hidden");
  }

  // Settings rendering
  function renderDecadeChips() {
    const set = new Set(state.catalog.map((t) => t.decade || "autre"));
    const decades = Array.from(set).sort();
    el.decadeChips.innerHTML = "";
    const allBtn = document.createElement("button");
    allBtn.className = `chip ${state.prefs.decades.length === 0 ? "active" : ""}`;
    allBtn.textContent = "Toutes";
    allBtn.addEventListener("click", () => {
      state.prefs.decades = [];
      savePrefs();
      renderDecadeChips();
    });
    el.decadeChips.appendChild(allBtn);

    decades.forEach((dec) => {
      const btn = document.createElement("button");
      const active = state.prefs.decades.includes(dec);
      btn.className = `chip ${active ? "active" : ""}`;
      btn.textContent = dec === "autre" ? "Sans année" : dec;
      btn.addEventListener("click", () => {
        if (active) state.prefs.decades = state.prefs.decades.filter((d) => d !== dec);
        else state.prefs.decades.push(dec);
        savePrefs();
        renderDecadeChips();
      });
      el.decadeChips.appendChild(btn);
    });
  }

  function renderPlayers() {
    el.playersList.innerHTML = "";
    if (state.prefs.players.length === 0) {
      el.playersList.innerHTML = `<p class="muted" style="margin:0 0 6px;">Mode libre (aucun joueur configuré).</p>`;
      return;
    }
    const sorted = [...state.prefs.players].sort((a, b) => b.score - a.score);
    sorted.forEach((p) => {
      const row = document.createElement("div");
      row.className = "player-row";
      row.innerHTML = `<strong>${escapeHtml(p.name)}</strong><span>${p.score} pt(s)</span>`;
      const del = document.createElement("button");
      del.type = "button";
      del.className = "chip";
      del.textContent = "✕";
      del.addEventListener("click", () => {
        state.prefs.players = state.prefs.players.filter((x) => x !== p);
        savePrefs();
        renderPlayers();
      });
      row.appendChild(del);
      el.playersList.appendChild(row);
    });
  }

  function renderHistoryStat() {
    el.historyStat.textContent = `${state.prefs.playedIds.length} / ${state.catalog.length} titre(s) déjà joué(s).`;
  }

  function renderSettings() {
    el.optSeamless.checked = state.prefs.seamless;
    el.optOfflineOnly.checked = state.prefs.offlineOnly;
    el.optGuessBar.checked = state.prefs.showGuessBar;
    el.minStepsChips.querySelectorAll(".chip").forEach((btn) => {
      btn.classList.toggle("active", Number(btn.dataset.min) === state.prefs.minSteps);
    });
    renderPlayers();
    renderHistoryStat();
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
  el.btnNextTrack.addEventListener("click", pickNextTrack);
  $("btn-reload-cat").addEventListener("click", loadCatalog);
  $("btn-sync-cat").addEventListener("click", loadCatalog);

  el.progressBar.addEventListener("click", (e) => {
    if (!state.track) return;
    const rect = el.progressBar.getBoundingClientRect();
    const frac = Math.max(0, Math.min(1, (e.clientX - rect.left) / rect.width));
    const dur = activeLoopDur || state.track.duration || 16;
    const seekSec = frac * dur;
    pausedOffset = seekSec;
    el.progressFill.style.width = `${frac * 100}%`;
    el.timeNow.textContent = fmtTime(seekSec);
    if (state.isPlaying) {
      playUrlAt(stepUrl(state.track, state.playingStep), seekSec, 0.015);
    }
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
  $("btn-clear-cache").addEventListener("click", clearAudioCache);

  el.minStepsChips.querySelectorAll(".chip").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.prefs.minSteps = Number(btn.dataset.min);
      savePrefs();
      renderSettings();
    });
  });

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
  });

  $("btn-reset-scores").addEventListener("click", () => {
    state.prefs.players.forEach((p) => (p.score = 0));
    savePrefs();
    renderPlayers();
  });

  $("btn-reset-history").addEventListener("click", () => {
    state.prefs.playedIds = [];
    savePrefs();
    renderHistoryStat();
  });

  window.addEventListener("online", updateNetworkBadge);
  window.addEventListener("offline", updateNetworkBadge);

  if ("serviceWorker" in navigator) {
    navigator.serviceWorker.register("./sw.js").catch(() => {});
  }

  updateNetworkBadge();
  loadCatalog();
})();
