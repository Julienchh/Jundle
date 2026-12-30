(() => {
  "use strict";

  const ICON_PATHS = {
    drums: '<path d="m2 2 8 8"/><path d="m22 2-8 8"/><ellipse cx="12" cy="11" rx="9" ry="4"/><path d="M3 11v6c0 2.2 4 4 9 4s9-1.8 9-4v-6"/><path d="M7 14.5v5"/><path d="M12 15v6"/><path d="M17 14.5v5"/>',
    bass: '<path d="M11 3v12.5a3.5 3.5 0 1 1-2-3.16V6l9-2v9.5a3.5 3.5 0 1 1-2-3.16V6.6"/>',
    guitar: '<path d="m19 5-6.5 6.5"/><path d="M17 3l4 4"/><path d="M9.5 11.5a4.5 4.5 0 1 0 3 7.5 3.5 3.5 0 0 0 1-5.5 3 3 0 0 0-4-2Z"/><circle cx="8.5" cy="15.5" r="1"/>',
    piano: '<rect x="3" y="5" width="18" height="14" rx="2"/><path d="M7 5v8"/><path d="M11 5v8"/><path d="M15 5v8"/><path d="M19 5v14"/><path d="M9 13v6"/><path d="M15 13v6"/>',
    keys_guitar: '<rect x="3" y="5" width="18" height="14" rx="2"/><path d="M7 5v8"/><path d="M11 5v8"/><path d="M15 5v8"/><path d="M9 13v6"/><path d="M15 13v6"/>',
    other: '<path d="M9 18V5l12-2v13"/><circle cx="6" cy="18" r="3"/><circle cx="18" cy="16" r="3"/>',
    vocals: '<path d="M12 2a3 3 0 0 0-3 3v7a3 3 0 0 0 6 0V5a3 3 0 0 0-3-3Z"/><path d="M19 10v2a7 7 0 0 1-14 0v-2"/><line x1="12" x2="12" y1="19" y2="22"/>',
    lock: '<rect width="18" height="11" x="3" y="11" rx="2" ry="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/>',
  };

  function iconSvg(name) {
    const inner = ICON_PATHS[name] || ICON_PATHS.other;
    return `<svg class="ico" viewBox="0 0 24 24" aria-hidden="true">${inner}</svg>`;
  }

  function escapeHtml(s) {
    return String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  }

  function fmtTime(sec) {
    if (!Number.isFinite(sec) || sec < 0) return "0:00";
    const s = Math.floor(sec);
    return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
  }

  function pad2(n) {
    return String(n).padStart(2, "0");
  }

  const $ = (id) => document.getElementById(id);
  const el = {
    round: $("v-round"),
    year: $("v-year"),
    conn: $("v-conn"),
    standby: $("v-standby"),
    standbyScores: $("v-standby-scores"),
    stage: $("v-stage"),
    turntable: $("v-turntable"),
    vinylGrooves: $("v-vinyl-grooves"),
    labelNum: $("v-label-num"),
    labelSub: $("v-label-sub"),
    mystery: $("v-mystery"),
    eyebrow: $("v-eyebrow"),
    headline: $("v-headline"),
    reveal: $("v-reveal"),
    artist: $("v-artist"),
    title: $("v-title"),
    revealMeta: $("v-reveal-meta"),
    progressFill: $("v-progress-fill"),
    timeNow: $("v-time-now"),
    timeTotal: $("v-time-total"),
    playState: $("v-play-state"),
    stepsCount: $("v-steps-count"),
    stepsList: $("v-steps-list"),
    guessesCard: $("v-guesses-card"),
    guessesCount: $("v-guesses-count"),
    guessesList: $("v-guesses-list"),
    scoresCard: $("v-scores-card"),
    scoresList: $("v-scores-list"),
  };

  let lastSeq = -1;
  let current = null;
  let anchorPerfMs = 0;
  let anchorPosSec = 0;
  let rafId = 0;

  function setConnStatus(ok, label) {
    const dot = el.conn.querySelector(".dot");
    const txt = el.conn.querySelector(".status-text");
    if (dot) dot.className = `dot ${ok ? "ok" : "warn"}`;
    if (txt) txt.textContent = label;
  }

  function setProgress(pos, dur) {
    const frac = dur > 0 ? Math.max(0, Math.min(1, pos / dur)) : 0;
    el.progressFill.style.transform = `scaleX(${frac})`;
    el.timeNow.textContent = fmtTime(pos);
    el.timeTotal.textContent = fmtTime(dur);
  }

  function tickLoop() {
    if (!current || !current.active || !current.isPlaying) {
      rafId = 0;
      return;
    }
    const dur = current.duration > 0 ? current.duration : 16;
    const elapsedSec = Math.max(0, (performance.now() - anchorPerfMs) / 1000);
    const pos = ((anchorPosSec + elapsedSec) % dur + dur) % dur;
    setProgress(pos, dur);
    rafId = requestAnimationFrame(tickLoop);
  }

  function renderVinyl(s) {
    const steps = Array.isArray(s.steps) ? s.steps : [];
    const count = Math.max(1, steps.length);
    const minR = 52;
    const maxR = 88;
    const span = count > 1 ? (maxR - minR) / (count - 1) : 0;

    let svg = "";
    for (let i = 0; i < count; i++) {
      const step = steps[i] || { unlocked: false, current: false };
      const r = count > 1 ? maxR - i * span : 70;
      const active = step.current || (s.revealed && s.playingStep === "reveal");
      const stroke = active ? "#e86440" : "#efe9de";
      const opacity = active ? (s.revealed ? 0.55 : 0.92) : step.unlocked ? 0.28 : 0.08;
      const width = active ? 2.2 : step.unlocked ? 1.5 : 1.1;
      svg += `<circle cx="116" cy="122" r="${r.toFixed(1)}" fill="none" stroke="${stroke}" stroke-opacity="${opacity}" stroke-width="${width}"/>`;
    }
    el.vinylGrooves.innerHTML = svg;
    el.labelNum.textContent = `N° ${pad2(s.round || 1)}`;
    el.labelSub.textContent = s.year ? String(s.year) : `${(s.unlockedStep || 0) + 1} / ${count}`;
    el.turntable.classList.toggle("is-playing", Boolean(s.isPlaying));
  }

  function renderScoreRows(container, players) {
    container.innerHTML = "";
    players.forEach((p, idx) => {
      const row = document.createElement("div");
      row.className = `v-score-row ${idx === 0 && p.score > 0 ? "leader" : ""}`;
      row.innerHTML = `
        <span class="player-rank">${pad2(idx + 1)}</span>
        <span class="player-name">${escapeHtml(p.name)}</span>
        <span class="v-score-pts">${p.score} ${p.score > 1 ? "pts" : "pt"}</span>
      `;
      container.appendChild(row);
    });
  }

  function renderState(s, ageMs) {
    current = s;
    const players = Array.isArray(s && s.players) ? s.players : [];

    if (!s || !s.active) {
      el.round.textContent = "En attente";
      el.year.classList.add("hidden");
      el.stage.classList.add("hidden");
      el.standby.classList.remove("hidden");
      if (players.length > 0) {
        el.standbyScores.classList.remove("hidden");
        renderScoreRows(el.standbyScores, players);
      } else {
        el.standbyScores.classList.add("hidden");
      }
      if (rafId) {
        cancelAnimationFrame(rafId);
        rafId = 0;
      }
      return;
    }

    el.standby.classList.add("hidden");
    el.stage.classList.remove("hidden");

    const steps = Array.isArray(s.steps) ? s.steps : [];
    const totalSteps = s.totalSteps || steps.length || 1;
    const unlockedCount = s.revealed ? totalSteps : Math.min(totalSteps, (s.unlockedStep || 0) + 1);

    el.round.textContent = `Manche ${pad2(s.round || 1)}`;
    if (s.year) {
      el.year.textContent = String(s.year);
      el.year.classList.remove("hidden");
    } else {
      el.year.classList.add("hidden");
    }

    renderVinyl(s);

    // Mystery vs Revealed
    if (s.revealed && s.reveal) {
      el.mystery.classList.add("hidden");
      el.reveal.classList.remove("hidden");
      el.artist.textContent = s.reveal.artist || "";
      el.title.textContent = s.reveal.title || "";
      el.revealMeta.textContent = [
        s.reveal.year ? String(s.reveal.year) : null,
        s.reveal.bpm ? `${s.reveal.bpm} BPM` : null,
        `${totalSteps} ${totalSteps > 1 ? "pistes" : "piste"}`,
      ]
        .filter(Boolean)
        .join(" · ");
    } else {
      el.reveal.classList.add("hidden");
      el.mystery.classList.remove("hidden");
      const activeIdx = typeof s.playingStep === "number" ? s.playingStep : s.unlockedStep || 0;
      const curStep = steps[activeIdx] || steps[0];
      el.eyebrow.textContent = `Piste ${activeIdx + 1} sur ${totalSteps}`;
      el.headline.textContent = curStep ? curStep.label : "Morceau mystère";
    }

    // Play status + drift-free progress anchor
    const playDot = el.playState.querySelector(".dot");
    const playTxt = el.playState.querySelector(".status-text");
    if (playDot) playDot.className = `dot ${s.isPlaying ? "accent" : ""}`;
    if (playTxt) playTxt.textContent = s.isPlaying ? "Lecture en boucle" : "En pause";

    const dur = s.duration > 0 ? s.duration : 16;
    anchorPosSec = Number.isFinite(s.playbackPos) ? s.playbackPos : 0;
    anchorPerfMs = performance.now() - Math.max(0, Number(ageMs) || 0);

    if (s.isPlaying) {
      const elapsedSec = Math.max(0, (performance.now() - anchorPerfMs) / 1000);
      setProgress(((anchorPosSec + elapsedSec) % dur + dur) % dur, dur);
      if (!rafId) rafId = requestAnimationFrame(tickLoop);
    } else {
      if (rafId) {
        cancelAnimationFrame(rafId);
        rafId = 0;
      }
      setProgress(anchorPosSec, dur);
    }

    // Mixer rows
    el.stepsCount.textContent = `${unlockedCount} / ${totalSteps}`;
    el.stepsList.innerHTML = "";
    steps.forEach((step, idx) => {
      const row = document.createElement("div");
      row.className = `v-step-row ${step.unlocked ? "unlocked" : "locked"} ${step.current ? "current" : ""}`;
      const iconHtml = step.unlocked ? iconSvg(step.instrument) : iconSvg("lock");
      const stateHtml = step.current
        ? `<span class="track-state"><span class="dot accent" aria-hidden="true"></span><span>En écoute</span></span>`
        : step.unlocked
        ? `<span class="track-state"><span class="dot" aria-hidden="true"></span></span>`
        : `<span class="track-state"></span>`;
      row.innerHTML = `
        <span class="track-idx">${pad2(idx + 1)}</span>
        ${iconHtml}
        <span class="track-label">${escapeHtml(step.label)}</span>
        ${stateHtml}
      `;
      el.stepsList.appendChild(row);
    });

    // Guesses
    const guesses = Array.isArray(s.guesses) ? s.guesses : [];
    if (guesses.length > 0) {
      el.guessesCard.classList.remove("hidden");
      el.guessesCount.textContent = `${guesses.length} ${guesses.length > 1 ? "essais" : "essai"}`;
      el.guessesList.innerHTML = "";
      guesses.forEach((g) => {
        const dotClass = g.status === "right" ? "ok" : g.status === "artist" ? "warn" : "negative";
        const row = document.createElement("div");
        const text = g.title && g.artist ? `${g.title} — ${g.artist}` : g.title || g.label;
        row.className = `v-guess-row ${g.status}`;
        row.innerHTML = `
          <span class="guess-main">
            <span class="dot ${dotClass}" aria-hidden="true"></span>
            <span class="guess-text">${escapeHtml(text)}</span>
          </span>
          <span class="guess-badge">${escapeHtml(g.badge)}</span>
        `;
        el.guessesList.appendChild(row);
      });
    } else {
      el.guessesCard.classList.add("hidden");
    }

    // Scores
    if (players.length > 0) {
      el.scoresCard.classList.remove("hidden");
      renderScoreRows(el.scoresList, players);
    } else {
      el.scoresCard.classList.add("hidden");
    }
  }

  function applyEnvelope(envelope) {
    if (!envelope || typeof envelope !== "object") return;
    if (typeof envelope.seq === "number" && envelope.seq < lastSeq) return;
    if (typeof envelope.seq === "number") lastSeq = envelope.seq;
    renderState(envelope.state || null, envelope.ageMs || 0);
  }

  // Live SSE subscription with automatic reconnect
  let es = null;

  function connectEvents() {
    if (es) es.close();
    setConnStatus(false, "Connexion");
    es = new EventSource("/api/events");

    es.onopen = () => setConnStatus(true, "En direct");
    es.onmessage = (ev) => {
      setConnStatus(true, "En direct");
      try {
        applyEnvelope(JSON.parse(ev.data));
      } catch {}
    };
    es.onerror = () => {
      setConnStatus(false, "Reconnexion");
    };
  }

  // Keep car screen / mounted tablet awake when supported
  let wakeLock = null;
  async function requestWakeLock() {
    if (!("wakeLock" in navigator) || document.hidden) return;
    try {
      wakeLock = await navigator.wakeLock.request("screen");
    } catch {}
  }

  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) requestWakeLock();
  });
  window.addEventListener("pointerdown", () => {
    if (!wakeLock) requestWakeLock();
  }, { passive: true });

  // Initial state fetch (instant first paint even before SSE handshake settles)
  fetch("/api/state", { cache: "no-store" })
    .then((r) => (r.ok ? r.json() : null))
    .then((data) => { if (data) applyEnvelope(data); })
    .catch(() => {});

  connectEvents();
  requestWakeLock();
})();
