// Runnable self-check for Jundle frontend game logic (zero dependencies, zero spoilers).
// Evaluates web/app.js inside a lightweight DOM/Audio sandbox and verifies every fixed bug!

import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import vm from "node:vm";
import { fileURLToPath } from "node:url";

const ROOT = path.dirname(fileURLToPath(import.meta.url));
const appCode = fs.readFileSync(path.join(ROOT, "web", "app.js"), "utf8");
const viewCode = fs.readFileSync(path.join(ROOT, "web", "view.js"), "utf8");

// Minimal fake DOM element for headless Node execution of app.js
function makeEl(id = "") {
  const listeners = new Map();
  const classes = new Set();
  const attrs = new Map();
  const children = [];
  const el = {
    id,
    value: "",
    checked: false,
    disabled: false,
    dataset: {},
    style: {},
    textContent: "",
    _innerHTML: "",
    get innerHTML() { return this._innerHTML; },
    set innerHTML(v) { this._innerHTML = String(v); children.length = 0; },
    children,
    classList: {
      add(...cs) { cs.forEach((c) => classes.add(c)); },
      remove(...cs) { cs.forEach((c) => classes.delete(c)); },
      toggle(c, force) {
        if (force === undefined) {
          if (classes.has(c)) classes.delete(c); else classes.add(c);
        } else if (force) classes.add(c);
        else classes.delete(c);
      },
      contains(c) { return classes.has(c); },
    },
    setAttribute(k, v) { attrs.set(k, String(v)); },
    getAttribute(k) { return attrs.get(k) ?? null; },
    removeAttribute(k) { attrs.delete(k); },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    removeEventListener(type, fn) {
      const arr = listeners.get(type);
      if (arr) listeners.set(type, arr.filter((f) => f !== fn));
    },
    dispatchEvent(ev) {
      const arr = listeners.get(ev.type) || [];
      arr.forEach((fn) => fn(ev));
    },
    click() { this.dispatchEvent({ type: "click", preventDefault() {} }); },
    focus() {},
    appendChild(c) { children.push(c); return c; },
    querySelector(sel) {
      if (sel === ".dot" || sel === ".status-text" || sel === ".btn-label" || sel === "span") {
        if (!el._sub) el._sub = {};
        if (!el._sub[sel]) el._sub[sel] = makeEl(sel);
        return el._sub[sel];
      }
      return null;
    },
    querySelectorAll() { return []; },
    getBoundingClientRect() { return { left: 0, width: 100 }; },
  };
  return el;
}

const SAMPLE_CATALOG = [
  {
    id: "t_short", rev: "r1", artist: "Khaled", title: "Aïcha", year: 1996, decade: "1990s",
    duration: 18, start_sec: 40, ref_gain_db: -2,
    steps: [
      { instrument: "drums", label: "Batterie", file: "tracks/t_short/step_1.m4a" },
      { instrument: "bass", label: "Basse", file: "tracks/t_short/step_2.m4a" },
      { instrument: "guitar", label: "Guitare", file: "tracks/t_short/step_3.m4a" },
      { instrument: "other", label: "Mélodie", file: "tracks/t_short/step_4.m4a" },
      { instrument: "vocals", label: "Voix", file: "tracks/t_short/step_5.m4a" },
    ],
    reveal: "tracks/t_short/reveal.m4a",
  },
  {
    id: "t_apos", rev: "r1", artist: "Francis Cabrel", title: "Je l'aime à mourir", year: 1979, decade: "1970s",
    duration: 19, start_sec: 50, ref_gain_db: -1,
    steps: [
      { instrument: "guitar", label: "Guitare", file: "tracks/t_apos/step_1.m4a" },
      { instrument: "vocals", label: "Voix", file: "tracks/t_apos/step_2.m4a" },
    ],
    reveal: "tracks/t_apos/reveal.m4a",
  },
  {
    id: "t_sub_short", rev: "r1", artist: "Artiste Alpha", title: "Le temps", year: 1985, decade: "1980s",
    duration: 18, start_sec: 30, ref_gain_db: 0,
    steps: [
      { instrument: "drums", label: "Batterie", file: "tracks/t_sub_short/step_1.m4a" },
      { instrument: "vocals", label: "Voix", file: "tracks/t_sub_short/step_2.m4a" },
    ],
    reveal: "tracks/t_sub_short/reveal.m4a",
  },
  {
    id: "t_sub_long", rev: "r1", artist: "Bruno Pelletier", title: "Le Temps des cathédrales", year: 1998, decade: "1990s",
    duration: 20, start_sec: 60, ref_gain_db: 0,
    steps: [
      { instrument: "piano", label: "Piano", file: "tracks/t_sub_long/step_1.m4a" },
      { instrument: "vocals", label: "Voix", file: "tracks/t_sub_long/step_2.m4a" },
    ],
    reveal: "tracks/t_sub_long/reveal.m4a",
  },
  // 10 alphabetical "A..." tracks containing "soleil" to verify exact-title ranking beats A-Z truncation!
  ...Array.from({ length: 10 }, (_, i) => ({
    id: `t_az_${i}`, rev: "r1", artist: `AA Artiste ${i}`, title: `Sous le soleil ${i}`, year: 2000 + i, decade: "2000s",
    duration: 18, start_sec: 20, ref_gain_db: 0,
    steps: [{ instrument: "vocals", label: "Voix", file: `tracks/t_az_${i}/step_1.m4a` }],
    reveal: `tracks/t_az_${i}/reveal.m4a`,
  })),
  {
    id: "t_exact_z", rev: "r1", artist: "Zazie", title: "Soleil", year: 2005, decade: "2000s",
    duration: 18, start_sec: 20, ref_gain_db: 0,
    steps: [{ instrument: "vocals", label: "Voix", file: "tracks/t_exact_z/step_1.m4a" }],
    reveal: "tracks/t_exact_z/reveal.m4a",
  },
  {
    id: "t_duo", rev: "r1", artist: "Bigflo & Oli", title: "Dommage", year: 2017, decade: "2010s",
    duration: 18, start_sec: 25, ref_gain_db: 0,
    steps: [{ instrument: "vocals", label: "Voix", file: "tracks/t_duo/step_1.m4a" }],
    reveal: "tracks/t_duo/reveal.m4a",
  },
];

// Build sandbox exposing internals for direct assertions (strictly read-only instrumentation in RAM)
const elements = new Map();
const getEl = (id) => {
  if (!elements.has(id)) elements.set(id, makeEl(id));
  return elements.get(id);
};
const store = new Map();
let onlineFlag = true;
const audioInstances = [];
class FakeAudio {
  constructor(src = "") {
    this._src = src;
    this.muted = false;
    this.volume = 1;
    this.loop = false;
    this.currentTime = 0;
    this.duration = 210;
    this.readyState = 4;
    this.ended = false;
    this._ls = new Map();
    audioInstances.push(this);
  }
  get src() { return this._src; }
  set src(v) { this._src = v; }
  getAttribute(k) { return k === "src" ? (this._src || null) : null; }
  removeAttribute(k) { if (k === "src") this._src = ""; }
  addEventListener(t, fn) {
    if (!this._ls.has(t)) this._ls.set(t, []);
    this._ls.get(t).push(fn);
  }
  removeEventListener(t, fn) {
    if (this._ls.has(t)) this._ls.set(t, this._ls.get(t).filter((f) => f !== fn));
  }
  emit(t) { (this._ls.get(t) || []).slice().forEach((fn) => fn({ type: t })); }
  pause() {}
  load() {}
  play() {
    if (!this._src) return Promise.reject(new Error("NotSupportedError"));
    return Promise.resolve();
  }
}

class FakeAudioContext {
  constructor() { this.state = "running"; this.currentTime = 1.0; this.destination = {}; }
  resume() { this.state = "running"; return Promise.resolve(); }
  createAnalyser() { return { fftSize: 512, smoothingTimeConstant: 0.78, frequencyBinCount: 256, connect() {}, getByteFrequencyData() {} }; }
  createGain() { return { gain: { value: 1, setValueAtTime() {}, linearRampToValueAtTime() {}, cancelScheduledValues() {} }, connect() {} }; }
  createBufferSource() { return { buffer: null, loop: false, loopStart: 0, loopEnd: 0, connect() {}, start() {}, stop() {} }; }
  decodeAudioData() { return Promise.resolve({ duration: 18.5 }); }
  addEventListener() {}
}

let catalogPayload = { tracks: SAMPLE_CATALOG };
const postedStates = [];
const sandbox = {
  console,
  Math,
  Date,
  Set,
  Map,
  Array,
  Object,
  Number,
  String,
  Boolean,
  JSON,
  Promise,
  Error,
  RegExp,
  URL: class FakeURL {
    constructor(u, base) { this.href = u.startsWith("http") ? u : `https://jundle.local${u.startsWith("/") ? u : "/" + u}`; }
    static createObjectURL() { return "blob:silent-wav"; }
  },
  Blob: class FakeBlob {},
  ArrayBuffer,
  DataView,
  Uint8Array,
  AbortController,
  Audio: FakeAudio,
  MediaMetadata: class { constructor(o) { Object.assign(this, o); } },
  setTimeout,
  clearTimeout,
  setInterval: () => 0,
  clearInterval: () => {},
  requestAnimationFrame: (cb) => setTimeout(cb, 5),
  cancelAnimationFrame: clearTimeout,
  performance: { now: () => Date.now() },
  localStorage: {
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => store.set(k, String(v)),
  },
  navigator: {
    get onLine() { return onlineFlag; },
    mediaSession: { setActionHandler() {} },
  },
  document: {
    hidden: false,
    getElementById: getEl,
    createElement: (tag) => makeEl(tag),
    querySelectorAll: () => [],
    addEventListener() {},
  },
  window: null,
  fetch: async (url, opts) => {
    const s = String(url);
    if (s.includes("/api/state")) {
      if (opts && opts.body) postedStates.push(JSON.parse(opts.body));
      return { ok: true, json: async () => ({ ok: true, viewers: 1 }) };
    }
    if (s.includes("catalog.json")) {
      return { ok: true, json: async () => catalogPayload };
    }
    return { ok: true, arrayBuffer: async () => new ArrayBuffer(16) };
  },
};
sandbox.window = sandbox;
sandbox.window.location = { href: "https://jundle.local/play" };
sandbox.window.AudioContext = FakeAudioContext;
sandbox.window.addEventListener = () => {};

// Inject a tiny export hook right before the IIFE closing `})();` in memory only
const instrumented = appCode.replace(
  /\n\}\)\(\);\s*$/,
  `\n  window.__TEST__ = { state, revealAnswer, potentialPoints, startTrack, pickNextTrack, goPrevTrack, submitFreeTextGuess, getMatchingSuggestions, freeTextMatchesTitle, freeTextMatchesArtist, artistsMatch, rawSplitArtists, markTrackSolved, isTrackPlayed, loadCatalog, fullAudio, unlockFullAudioElement, buildLivePayload, getFullMode: () => fullMode };\n})();\n`
);
assert.ok(instrumented.includes("__TEST__"), "Failed to instrument app.js");
vm.runInNewContext(instrumented, sandbox);

// Wait for initial async loadCatalog() microtasks
await new Promise((r) => setTimeout(r, 30));
const T = sandbox.__TEST__;
assert.equal(T.state.catalog.length, SAMPLE_CATALOG.length, "Catalog should load");

// 1. Scoring bug: finding on step 1 of a 5-step track MUST award +5, NOT +1!
T.state.prefs.players = [{ name: "Julien", score: 0 }];
T.startTrack(SAMPLE_CATALOG[0], false); // 5-step Khaled - Aïcha
assert.equal(T.state.unlockedStep, 0);
T.revealAnswer();
assert.equal(T.state.unlockedStep, 4, "All steps unlocked after reveal");
assert.equal(T.potentialPoints(), 5, `Step 1 reveal must award 5 pts, got ${T.potentialPoints()}`);

// Verify step 3 of 5 awards +3
T.startTrack(SAMPLE_CATALOG[0], false);
T.state.unlockedStep = 2;
T.revealAnswer();
assert.equal(T.potentialPoints(), 3, `Step 3 reveal must award 3 pts, got ${T.potentialPoints()}`);

// 2. Short title (<6 chars) with artist name MUST win, NOT be rejected as "Bon artiste"!
T.startTrack(SAMPLE_CATALOG[0], false); // Khaled - Aïcha
T.submitFreeTextGuess("Khaled Aïcha");
assert.equal(T.state.revealed, true, "Typing 'Khaled Aïcha' must solve short title");
assert.equal(T.state.guesses[0].status, "right");

// 3. Apostrophe-insensitive free text & suggestions ("je laime a mourir")
T.startTrack(SAMPLE_CATALOG[1], false); // Francis Cabrel - Je l'aime à mourir
assert.ok(T.getMatchingSuggestions("je laime").some((t) => t.id === "t_apos"), "Apostrophe-less autocomplete must match");
T.submitFreeTextGuess("je laime a mourir");
assert.equal(T.state.revealed, true, "Apostrophe-less free text must win");

// 4. Anti-false-win: typing a longer distinct song ("Le Temps des cathédrales") MUST NOT win for "Le temps"!
T.startTrack(SAMPLE_CATALOG[2], false); // Artiste Alpha - Le temps
T.submitFreeTextGuess("Le Temps des cathédrales");
assert.equal(T.state.revealed, false, "Different longer title must NOT false-win on short substring target");
assert.equal(T.state.guesses[0].status, "wrong");

// 5. Autocomplete relevance ranking: exact title "Soleil" (Zazie) MUST appear in top 8 despite 10 "AA..." tracks!
const sug = T.getMatchingSuggestions("Soleil");
assert.equal(sug[0].id, "t_exact_z", `Exact title 'Soleil' must rank #1, got ${sug[0]?.title}`);

// 6. Band name "&" preserved in Artist Filter & generic names don't falsely collide
assert.deepEqual(Array.from(T.rawSplitArtists("Bigflo & Oli")), ["Bigflo & Oli"]);
assert.equal(T.artistsMatch("Michel", "Michel Berger"), false);
assert.equal(T.freeTextMatchesArtist("Jacques Brel", "Les Frères Jacques"), false);

// 7. Played persistence across MP3 hash replacement (playedKeys survives new track.id!)
T.state.prefs.playedIds = [];
T.state.prefs.playedKeys = [];
T.markTrackSolved(SAMPLE_CATALOG[0]);
const replacedMaster = { ...SAMPLE_CATALOG[0], id: "t_short_NEW_HASH" };
assert.equal(T.isTrackPlayed(replacedMaster), true, "Replaced MP3 with new hash must stay marked played!");

// 8. Offline drop NEVER wipes permanent playedIds!
T.state.prefs.playedIds = ["t_short"];
T.state.prefs.playedKeys = ["khaled||aicha"];
T.state.cachedTrackIds.clear();
T.state.cachedTrackIds.add("t_short");
onlineFlag = false;
T.pickNextTrack(false);
assert.ok(T.state.prefs.playedIds.includes("t_short"), "Temporary offline cycle must NOT erase playedIds!");
onlineFlag = true;

// 9. Session anti-repeat: even skipped tracks don't come back until the whole pool has been seen!
T.state.prefs.playedIds = [];
T.state.prefs.playedKeys = [];
T.state.sessionSeenIds.clear();
T.state.upNext = [];
const seenRun = new Set();
for (let i = 0; i < SAMPLE_CATALOG.length; i++) {
  T.pickNextTrack(false);
  assert.ok(!seenRun.has(T.state.track.id), `Track ${T.state.track.id} repeated before pool exhausted (step ${i})`);
  seenRun.add(T.state.track.id);
}

// 10. Mobile fullAudio gesture unlock uses real silent WAV & Reveal while paused STILL upgrades to full song!
T.unlockFullAudioElement();
assert.ok(T.fullAudio.src, "fullAudio unlock must attach silent WAV src before play()");
T.startTrack(SAMPLE_CATALOG[0], false); // paused!
assert.equal(T.state.isPlaying, false);
T.revealAnswer();
T.fullAudio.readyState = 4;
T.fullAudio.emit("loadedmetadata");
T.fullAudio.emit("seeked");
await new Promise((r) => setTimeout(r, 30));
assert.equal(T.getFullMode(), true, "Reveal while paused must still transition smoothly into fullMode!");
assert.equal(T.state.isPlaying, true, "Full song must be playing after Reveal upgrade");

// 11. Live payload includes fullMode boolean
const lp = T.buildLivePayload();
assert.equal(lp.fullMode, true);

// 12. Syntax & bootId check on web/view.js
assert.ok(viewCode.includes("lastBootId") && viewCode.includes("s.fullMode"), "view.js must support bootId & fullMode");

console.log("OK — test_app_logic.mjs: ALL 12 GAME LOGIC CHECKS PASSED");
process.exit(0);
