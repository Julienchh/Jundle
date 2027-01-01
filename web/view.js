(() => {
  "use strict";

  const INST_KEYS = new Set(["drums", "bass", "guitar", "piano", "keys_guitar", "other", "vocals"]);
  const LOCK_SVG = '<svg class="ico" viewBox="0 0 24 24" aria-hidden="true"><rect width="18" height="11" x="3" y="11" rx="2" ry="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/></svg>';

  function iconSvg(name) {
    if (name === "lock") return LOCK_SVG;
    const key = INST_KEYS.has(name) ? name : "other";
    return `<span class="inst-ico" style="--ico-url:url('/icons/${key}.svg')" aria-hidden="true"></span>`;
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
    clues: $("v-clues"),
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

  let lastBootId = null;
  let lastSeq = -1;
  let lastHeartbeatMs = performance.now();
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
    // Stop spinning if server state has been silent for >3 min (phone closed/disconnected)
    if (elapsedSec > 180) {
      el.turntable.classList.remove("is-playing");
      rafId = 0;
      return;
    }
    const rawPos = anchorPosSec + elapsedSec;
    const pos = current.fullMode
      ? Math.min(dur, rawPos)
      : ((rawPos % dur) + dur) % dur;
    setProgress(pos, dur);
    if (current.fullMode && rawPos >= dur) {
      el.turntable.classList.remove("is-playing");
      rafId = 0;
      return;
    }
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

    if (el.clues) {
      const clues = Array.isArray(s.clues) ? s.clues : [];
      if (clues.length === 0) {
        el.clues.innerHTML = "";
        el.clues.classList.add("hidden");
      } else {
        const POP_LEVEL = { culte: 4, hit: 3, connu: 2, pepite: 1 };
        const RANK_SHORT = { top1: "N°1", top3: "Top 3", top10: "Top 10", deep: "Hors Top 10" };
        const CERT_SHORT = { diamant: "Diamant", platine: "Platine", or: "Or", argent: "Argent" };
        const meterHtml = (lvl, tierKey) => {
          let bars = "";
          for (let i = 1; i <= 4; i++) {
            bars += `<i class="${i <= lvl ? "on" : ""}"></i>`;
          }
          return `<span class="pop-meter pop-${escapeHtml(tierKey)}" aria-hidden="true">${bars}</span>`;
        };
        el.clues.innerHTML = clues.map((c) => {
          if (c.kind === "popularity") {
            const lvl = POP_LEVEL[c.key] || 2;
            const cls = c.key === "culte" ? " is-culte" : c.key === "pepite" ? " is-rare" : "";
            return `<div class="v-clue-cell"><span class="v-clue-kicker">Popularité</span><span class="v-clue-val${cls}">${meterHtml(lvl, c.key)}<span>${escapeHtml(c.label)}</span></span></div>`;
          }
          if (c.kind === "artist_rank") {
            const shortVal = RANK_SHORT[c.key] || c.label;
            const dot = c.key === "top1" ? '<span class="dot accent" aria-hidden="true"></span>' : "";
            return `<div class="v-clue-cell"><span class="v-clue-kicker">Chez l'artiste</span><span class="v-clue-val">${dot}<span>${escapeHtml(shortVal)}</span></span></div>`;
          }
          const certVal = CERT_SHORT[c.key] || c.label;
          return `<div class="v-clue-cell"><span class="v-clue-kicker">Certification FR</span><span class="v-clue-val"><span class="cert-dot cert-${escapeHtml(c.key)}" aria-hidden="true"></span><span>${escapeHtml(certVal)}</span></span></div>`;
        }).join("");
        el.clues.classList.remove("hidden");
      }
    }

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
    const stalePlaying = Boolean(s.isPlaying) && Math.max(0, Number(ageMs) || 0) > 180000;
    const effPlaying = Boolean(s.isPlaying) && !stalePlaying;
    el.turntable.classList.toggle("is-playing", effPlaying);
    const playDot = el.playState.querySelector(".dot");
    const playTxt = el.playState.querySelector(".status-text");
    if (playDot) playDot.className = `dot ${effPlaying ? "accent" : ""}`;
    if (playTxt) {
      playTxt.textContent = effPlaying
        ? (s.fullMode ? "Morceau complet" : "Lecture en boucle")
        : "En pause";
    }

    const dur = s.duration > 0 ? s.duration : 16;
    anchorPosSec = Number.isFinite(s.playbackPos) ? s.playbackPos : 0;
    anchorPerfMs = performance.now() - Math.max(0, Number(ageMs) || 0);

    if (effPlaying) {
      const elapsedSec = Math.max(0, (performance.now() - anchorPerfMs) / 1000);
      const rawPos = anchorPosSec + elapsedSec;
      const pos = s.fullMode ? Math.min(dur, rawPos) : (((rawPos % dur) + dur) % dur);
      setProgress(pos, dur);
      if (!rafId) rafId = requestAnimationFrame(tickLoop);
    } else {
      if (rafId) {
        cancelAnimationFrame(rafId);
        rafId = 0;
      }
      setProgress(Math.min(dur, anchorPosSec), dur);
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
    lastHeartbeatMs = performance.now();
    // Reset sequence counter whenever the server restarts (new bootId) so /view never freezes
    if (envelope.bootId && envelope.bootId !== lastBootId) {
      lastBootId = envelope.bootId;
      lastSeq = -1;
    }
    if (typeof envelope.seq === "number" && envelope.seq < lastSeq) return;
    if (typeof envelope.seq === "number") lastSeq = envelope.seq;
    renderState(envelope.state || null, envelope.ageMs || 0);
  }

  function fetchSnapshot() {
    return fetch("/api/state", { cache: "no-store" })
      .then((r) => (r.ok ? r.json() : null))
      .then((data) => {
        if (data) applyEnvelope(data);
      })
      .catch(() => {});
  }

  // Live SSE subscription with automatic reconnect & zombie-socket watchdog
  let es = null;

  function connectEvents() {
    if (es) es.close();
    setConnStatus(false, "Connexion");
    es = new EventSource("/api/events");

    es.onopen = () => {
      lastHeartbeatMs = performance.now();
      setConnStatus(true, "En direct");
    };
    es.addEventListener("ping", () => {
      lastHeartbeatMs = performance.now();
      setConnStatus(true, "En direct");
    });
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

  // Watchdog: recover automatically from half-open Cloudflare/Wi-Fi SSE sockets or tab sleep
  setInterval(() => {
    const staleMs = performance.now() - lastHeartbeatMs;
    if (!es || es.readyState !== EventSource.OPEN || staleMs > 45000) {
      fetchSnapshot();
      if (!es || es.readyState === EventSource.CLOSED || staleMs > 45000) {
        connectEvents();
      }
    }
  }, 15000);

  // Keep car screen / mounted tablet awake when supported
  let wakeLock = null;
  async function requestWakeLock() {
    if (!("wakeLock" in navigator) || document.hidden) return;
    try {
      wakeLock = await navigator.wakeLock.request("screen");
    } catch {}
  }

  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) {
      requestWakeLock();
      fetchSnapshot();
      if (!es || es.readyState !== EventSource.OPEN || performance.now() - lastHeartbeatMs > 30000) {
        connectEvents();
      }
    }
  });
  window.addEventListener("online", () => {
    fetchSnapshot();
    connectEvents();
  });
  window.addEventListener("pointerdown", () => {
    if (!wakeLock) requestWakeLock();
  }, { passive: true });

  // Initial state fetch (instant first paint even before SSE handshake settles)
  fetchSnapshot();

  connectEvents();
  requestWakeLock();
})();
