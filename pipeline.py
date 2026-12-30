#!/usr/bin/env python3
"""Bandle FR — Smart offline audio pipeline.

Scans an input folder of audio tracks, detects the most recognizable chorus/hook
aligned to musical beats, separates 6 stems with BS-RoFormer-SW (GPU), filters
out ghost/silent stems, orders instruments from least to most recognizable,
builds car-normalized cumulative AAC (.m4a) clips with stripped metadata, and
writes catalog.json for the offline PWA.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.parse
import urllib.request
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import librosa
import mutagen
import numpy as np
import soundfile as sf
from scipy.ndimage import maximum_filter1d, uniform_filter1d
from scipy.signal import butter, sosfiltfilt

PIPELINE_VERSION = 12
MAX_STEPS = 5
AUDIO_EXTENSIONS = {".mp3", ".flac", ".m4a", ".wav", ".ogg", ".opus", ".aac", ".wma"}
DEFAULT_VOCAL_MODELS = (
    "mel_band_roformer_instrumental_becruily.ckpt",
    "bs_roformer_instrumental_resurrection_unwa.ckpt",
)
DEFAULT_MODEL = "BS-Roformer-SW.ckpt"
AAC_BITRATE = "256k"
SAMPLE_RATE = 44100
PAD_SEC = 3.0
PICKUP_SEARCH_SEC = 0.85
LOOP_MARGIN_SEC = 0.25
MIN_LOOP_SEC = 15.0
MAX_LOOP_SEC = 25.5
TARGET_LOOP_SEC = 19.0
MIN_LOOP_VOCAL_DB = -14.5
MIN_LOOP_VOCAL_ACTIVE = 0.45

STEM_LABELS = {
    "drums": "Batterie",
    "bass": "Basse",
    "other": "Mélodie & Autre",
    "guitar": "Guitare",
    "piano": "Piano",
    "keys_guitar": "Guitare & Claviers",
    "vocals": "Voix",
}

# Pro-calibrated thresholds (safe with Stage-1 vocal removal + +6.5 dB boost cap):
# keeps genuine 5th instruments (e.g. rhythm guitar / piano at -16..-18.5 dB with >=76% continuity)
# while still rejecting -21..-24 dB shredded bleed ghosts.
STEM_THRESHOLDS = {
    "drums": {"rel_db": -18.5, "active_frac": 0.20},
    "bass": {"rel_db": -15.8, "active_frac": 0.65},
    "other": {"rel_db": -16.0, "active_frac": 0.50},
    "guitar": {"rel_db": -18.8, "active_frac": 0.76},
    "piano": {"rel_db": -18.8, "active_frac": 0.76},
    "vocals": {"rel_db": -18.0, "active_frac": 0.22},
}

CLEANUP_PATTERNS = [
    re.compile(r"\s*\[[A-Za-z0-9_-]{8,16}\]\s*$"),  # yt-dlp / YouTube IDs
    re.compile(
        r"\s*[\(\[]\s*(official|officiel|clip|audio|video|vidéo|lyrics?|paroles?|hd|hq|4k|remaster(ed)?|live|version|original|explicit|topic|ft\.?|feat\.?).*?[\)\]]",
        re.I,
    ),
    re.compile(r"\s*[-–—|]\s*(official|clip officiel|audio officiel|paroles|lyrics).*$", re.I),
    re.compile(r"^\s*\d{1,3}\s*[-._]\s*"),
]

SEPARATOR_RE = re.compile(r"\s+(?:-|–|—|\||_)\s+")


def run_ffmpeg(args: list[str]) -> subprocess.CompletedProcess[str]:
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", *args]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"ffmpeg failed ({res.returncode}): {res.stderr.strip()}")
    return res


def file_fingerprint(path: Path) -> str:
    """Fast content hash (first 64KB + last 64KB + size), independent of filename."""
    size = path.stat().st_size
    h = hashlib.sha256()
    h.update(str(size).encode())
    with path.open("rb") as f:
        h.update(f.read(65536))
        if size > 65536:
            f.seek(max(0, size - 65536))
            h.update(f.read(65536))
    return h.hexdigest()[:12]


def clean_text(text: str) -> str:
    s = text.strip()
    for pat in CLEANUP_PATTERNS:
        s = pat.sub("", s)
    return re.sub(r"\s+", " ", s).strip(" -_")


def _norm_lookup(text: str) -> str:
    s = unicodedata.normalize("NFD", text or "")
    s = "".join(c for c in s if unicodedata.category(c) != "Mn").lower()
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def _load_known_tracklists() -> list[tuple[str, str, set[str]]]:
    """Load optional local tracklists (input.txt / crash-test.txt) to clean tagless filenames."""
    known: list[tuple[str, str, set[str]]] = []
    seen: set[tuple[str, str]] = set()
    base = Path(__file__).resolve().parent
    for fname in ("input.txt", "crash-test.txt"):
        p = base / fname
        if not p.exists():
            continue
        for line in p.read_text(encoding="utf-8", errors="ignore").splitlines():
            if " - " not in line:
                continue
            a, t = [x.strip() for x in line.split(" - ", 1)]
            if a and t and (a, t) not in seen:
                seen.add((a, t))
                toks = set(_norm_lookup(f"{a} {t}").split())
                known.append((a, t, toks))
    return known


_KNOWN_TRACKLISTS: list[tuple[str, str, set[str]]] | None = None


def match_known_track(raw_text: str) -> tuple[str, str] | None:
    global _KNOWN_TRACKLISTS
    if _KNOWN_TRACKLISTS is None:
        _KNOWN_TRACKLISTS = _load_known_tracklists()
    q_norm = _norm_lookup(raw_text)
    q_toks = set(q_norm.split())
    if len(q_toks) < 2:
        return None
    best: tuple[float, str, str] | None = None
    for a, t, toks in _KNOWN_TRACKLISTS:
        if not toks:
            continue
        # Require all distinctive words (>=3 chars) of artist+title to be present in filename
        sig = {w for w in toks if len(w) >= 3} or toks
        overlap = len(sig & q_toks) / len(sig)
        if overlap >= 0.85:
            score = overlap + len(sig) * 0.01
            if best is None or score > best[0]:
                best = (score, a, t)
    return (best[1], best[2]) if best else None


_YEAR_CACHE_LOCK = threading.Lock()


def lookup_itunes_metadata(
    artist: str,
    title: str,
    cache_path: Path | None = None,
) -> dict[str, Any]:
    """Fetch original release year (and clean artist/title if tagless) via iTunes FR Search API.

    ponytail: takes min(releaseDate) across top 25 matching iTunes FR results to bypass Best-Of
    compilations without needing an API key or MusicBrainz's 1 req/s rate limit; occasional box-set
    dates can be ±1-2 years off -> override in overrides.json if ever needed.
    """
    if not title:
        return {}

    unknown_artist = not artist or artist == "Inconnu"
    term = title if unknown_artist else f"{artist} {title}"
    key = f"{_norm_lookup(artist)}||{_norm_lookup(title)}"
    if cache_path and cache_path.exists():
        with _YEAR_CACHE_LOCK:
            try:
                cache = json.loads(cache_path.read_text(encoding="utf-8"))
                if key in cache:
                    cached = cache[key]
                    return {"year": cached} if isinstance(cached, int) else (cached or {})
            except Exception:
                pass

    result: dict[str, Any] = {}
    try:
        q = urllib.parse.urlencode({
            "term": term,
            "country": "FR",
            "media": "music",
            "entity": "song",
            "limit": 25,
        })
        req = urllib.request.Request(
            f"https://itunes.apple.com/search?{q}",
            headers={"User-Agent": "bandle-fr/1.0"},
        )
        with urllib.request.urlopen(req, timeout=6) as resp:
            results = json.loads(resp.read().decode("utf-8")).get("results", [])

        if unknown_artist and results:
            # Infer artist + title from best overlapping iTunes item, then compute min year across all copies
            q_toks = {w for w in _norm_lookup(title).split() if len(w) >= 2}
            best_item = None
            best_score = 0.0
            for item in results:
                cand_toks = {w for w in _norm_lookup(f"{item.get('artistName','')} {item.get('trackName','')}").split() if len(w) >= 2}
                if not cand_toks:
                    continue
                inter = len(q_toks & cand_toks)
                score = inter / max(1, len(cand_toks))
                if inter >= 2 and score > best_score:
                    best_score = score
                    best_item = item
            if best_item and best_score >= 0.45:
                artist = clean_text(str(best_item.get("artistName", "")))
                title = clean_text(str(best_item.get("trackName", "")))
                if artist:
                    result["artist"] = artist
                if title:
                    result["title"] = title

        na, nt = _norm_lookup(artist), _norm_lookup(title)
        a_last = na.split()[-1] if na else ""
        t_toks = {w for w in nt.split() if len(w) >= 3}
        years: list[int] = []
        for item in results:
            ia = _norm_lookup(item.get("artistName", ""))
            it = _norm_lookup(item.get("trackName", ""))
            rd = str(item.get("releaseDate", ""))
            if len(rd) < 4 or not rd[:4].isdigit():
                continue
            yr = int(rd[:4])
            if not (1920 <= yr <= 2027):
                continue
            artist_ok = (na and (na in ia or ia in na)) or (len(a_last) >= 4 and a_last in ia.split())
            it_toks = set(it.split())
            title_ok = (nt and (nt in it or it in nt)) or (len(t_toks) >= 2 and t_toks.issubset(it_toks))
            if artist_ok and title_ok:
                years.append(yr)
        if years:
            result["year"] = min(years)
        time.sleep(0.12)
    except Exception:
        return {}

    if cache_path:
        with _YEAR_CACHE_LOCK:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            try:
                cache = json.loads(cache_path.read_text(encoding="utf-8")) if cache_path.exists() else {}
            except Exception:
                cache = {}
            cache[key] = result
            tmp_cache = cache_path.with_suffix(".json.tmp")
            tmp_cache.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp_cache, cache_path)
    return result


def extract_metadata(path: Path) -> dict[str, Any]:
    """Read artist/title/year from audio tags with smart filename cleanup & tracklist fallback."""
    artist = ""
    title = ""
    year: int | None = None

    try:
        audio = mutagen.File(str(path), easy=True)
        if audio is not None:
            raw_artist = audio.get("artist") or audio.get("albumartist")
            raw_title = audio.get("title")
            raw_date = audio.get("date") or audio.get("originaldate") or audio.get("year")
            if raw_artist:
                artist = clean_text(str(raw_artist[0]))
            if raw_title:
                title = clean_text(str(raw_title[0]))
            if raw_date:
                m = re.search(r"(19\d{2}|20\d{2})", str(raw_date[0]))
                if m:
                    year = int(m.group(1))
    except Exception:
        pass

    if not artist or not title:
        cleaned_stem = clean_text(path.stem)
        # Try clean separators: " - ", " – ", " — ", " | ", " _ "
        parts = SEPARATOR_RE.split(cleaned_stem, maxsplit=1)
        if len(parts) == 2 and parts[0].strip() and parts[1].strip():
            artist = artist or clean_text(parts[0])
            title = title or clean_text(parts[1])
        elif "_" in cleaned_stem and cleaned_stem.count("_") == 1:
            fa, ft = cleaned_stem.split("_", 1)
            if len(fa.strip()) >= 2 and len(ft.strip()) >= 2:
                artist = artist or clean_text(fa)
                title = title or clean_text(ft)
        else:
            known = match_known_track(cleaned_stem)
            if known:
                artist = artist or known[0]
                title = title or known[1]
            else:
                title = title or cleaned_stem
                artist = artist or "Inconnu"

    decade = f"{(year // 10) * 10}s" if year else None
    return {"artist": artist, "title": title, "year": year, "decade": decade}


def decode_to_wav(src: Path, dst_wav: Path, sr: int = SAMPLE_RATE) -> tuple[np.ndarray, int]:
    """Decode any audio format reliably via FFmpeg to stereo float32 WAV.

    Caps decoded inter-sample peaks (hot-mastered MP3s frequently overshoot 1.0..1.7)
    to 0.95 so audio-separator's internal max_peak=0.98 normalizer never silently
    attenuates separated stems relative to orig_clip.
    """
    run_ffmpeg(["-i", str(src), "-ac", "2", "-ar", str(sr), "-c:a", "pcm_f32le", str(dst_wav)])
    data, rate = sf.read(str(dst_wav), dtype="float32", always_2d=True)
    peak = float(np.max(np.abs(data))) if data.size else 0.0
    if peak > 0.95:
        data = (data * (0.95 / peak)).astype(np.float32)
    return data, rate


def _normalize_01(arr: np.ndarray) -> np.ndarray:
    lo = float(np.percentile(arr, 10))
    hi = float(np.percentile(arr, 95))
    if hi - lo < 1e-8:
        return np.zeros_like(arr, dtype=np.float32)
    return np.clip((arr - lo) / (hi - lo), 0.0, 1.0).astype(np.float32)


def _checkerboard_novelty(sim: np.ndarray, half_width: int) -> np.ndarray:
    """Foote (2000) Gaussian-tapered checkerboard novelty along main diagonal -> peaks at section boundaries."""
    n = sim.shape[0]
    w = max(2, min(half_width, n // 4))
    g = np.exp(-0.5 * (np.linspace(-2.0, 2.0, 2 * w) ** 2))
    kern = np.outer(g, g)
    sign = np.ones((2 * w, 2 * w), dtype=np.float32)
    sign[:w, w:] = -1.0
    sign[w:, :w] = -1.0
    kern = (kern * sign).astype(np.float32)

    nov = np.zeros(n, dtype=np.float32)
    for i in range(w, n - w):
        patch = sim[i - w : i + w, i - w : i + w]
        nov[i] = float(np.sum(patch * kern))
    return np.maximum(0.0, nov)


def _distinct_repeat_score(diag_mean: np.ndarray, clip_units: int, max_repeats: int = 3) -> np.ndarray:
    """Count genuinely distinct non-overlapping chorus recurrences (prevents adjacent-beat & vamp inflation)."""
    m = diag_mean.shape[0]
    scores = np.zeros(m, dtype=np.float32)
    min_sep = max(1, clip_units)
    for i in range(m):
        row = diag_mean[i].copy()
        # Exclude self-overlap band
        lo = max(0, i - min_sep + 1)
        hi = min(m, i + min_sep)
        row[lo:hi] = -1.0

        # Downweight back-to-back outro/bridge vamps; full weight for choruses separated by a verse
        dist = np.abs(np.arange(m) - i)
        vamp_mask = (dist >= min_sep) & (dist < int(1.6 * min_sep))
        row[vamp_mask] *= 0.65

        total = 0.0
        for _ in range(max_repeats):
            j = int(np.argmax(row))
            val = float(row[j])
            if val <= 0.35:
                break
            total += val
            # Suppress neighborhood around this peak so we don't recount the same occurrence
            row[max(0, j - min_sep + 1) : min(m, j + min_sep)] = -1.0
        scores[i] = total / float(max_repeats)
    return scores


def _finalize_candidate(
    stereo: np.ndarray,
    sr: int,
    start_sec: float,
    end_sec: float,
    bpm: int,
    target_sec: float,
    meter_hint: int = 4,
) -> tuple[float, float, int]:
    """Clamp duration, measure exact local loop period T (8-16 bars, 15-26s), and phase-lock to +-1 ms."""
    total_sec = len(stereo) / sr
    eff_target = max(target_sec, TARGET_LOOP_SEC)
    dur = end_sec - start_sec
    if dur < 13.5:
        end_sec = min(total_sec, start_sec + eff_target)
    elif dur > MAX_LOOP_SEC + 3.0:
        end_sec = start_sec + eff_target

    start_sec, end_sec, local_bpm = find_exact_local_loop(
        stereo, sr, start_sec, end_sec - start_sec, target_sec=eff_target, meter_hint=meter_hint
    )
    if local_bpm > 0:
        bpm = local_bpm
    start_sec, end_sec = refine_loop_boundaries(stereo, sr, start_sec, end_sec)
    return round(start_sec, 4), round(end_sec, 4), bpm


def detect_candidate_segments(
    stereo: np.ndarray,
    sr: int,
    target_sec: float = 16.0,
    max_candidates: int = 6,
) -> tuple[list[tuple[float, float, int]], np.ndarray]:
    """Return ranked distinct chorus/section candidates + bar downbeat timestamps.

    Candidate #1 is refined immediately (exact beat-locked loop) and is bit-identical
    to V12's top chorus selection. Candidates #2..#max_candidates are non-overlapping
    distinct sections returned raw and refined lazily only if Candidate #1 lacks vocals.

    ponytail: pure librosa/numpy MIR heuristic (no external neural structure weights);
    known ceiling is free-tempo rubato chansons without steady meter -> override in overrides.json.
    """
    total_sec = len(stereo) / sr
    if total_sec <= target_sec + 3.0:
        return [(0.0, total_sec, 0)], np.zeros(0, dtype=np.float32)

    mono_22k = librosa.resample(stereo.mean(axis=1), orig_sr=sr, target_sr=22050)
    sr_a = 22050
    hop = 512

    tempo_arr, beat_frames = librosa.beat.beat_track(y=mono_22k, sr=sr_a, hop_length=hop, trim=False)
    bpm = int(round(float(np.atleast_1d(tempo_arr)[0]))) if len(np.atleast_1d(tempo_arr)) else 0
    beat_times = librosa.frames_to_time(beat_frames, sr=sr_a, hop_length=hop)

    use_beats = len(beat_times) >= 24 and 45 <= bpm <= 210
    if use_beats:
        grid_frames = beat_frames.astype(int)
        grid_times = beat_times
    else:
        grid_times = np.arange(0.0, total_sec, 0.5)
        grid_frames = librosa.time_to_frames(grid_times, sr=sr_a, hop_length=hop)

    if len(grid_frames) < 16:
        start = max(0.0, total_sec * 0.25)
        return [(start, min(total_sec, start + target_sec), bpm)], np.zeros(0, dtype=np.float32)

    chroma = librosa.feature.chroma_cqt(y=mono_22k, sr=sr_a, hop_length=hop)
    mfcc = librosa.feature.mfcc(y=mono_22k, sr=sr_a, n_mfcc=14, hop_length=hop)[1:]  # drop c0 loudness
    rms = librosa.feature.rms(y=mono_22k, hop_length=hop)
    stft_mag = np.abs(librosa.stft(mono_22k, n_fft=2048, hop_length=hop))
    freqs = librosa.fft_frequencies(sr=sr_a, n_fft=2048)
    vocal_mask = (freqs >= 300.0) & (freqs <= 3400.0)
    bass_mask = (freqs >= 35.0) & (freqs <= 200.0)
    vocal_ratio = (stft_mag[vocal_mask].mean(axis=0) / (stft_mag.mean(axis=0) + 1e-8))[None, :]
    bass_energy = stft_mag[bass_mask].mean(axis=0)[None, :]

    max_frame = min(chroma.shape[1], mfcc.shape[1], rms.shape[1], vocal_ratio.shape[1], bass_energy.shape[1])
    valid_mask = grid_frames < max_frame
    grid_frames = grid_frames[valid_mask]
    grid_times = grid_times[valid_mask]
    n = len(grid_frames) - 1
    if n < 12:
        start = max(0.0, total_sec * 0.25)
        return [(start, min(total_sec, start + target_sec), bpm)], np.zeros(0, dtype=np.float32)

    sync_chroma = np.zeros((chroma.shape[0], n), dtype=np.float32)
    sync_mfcc = np.zeros((mfcc.shape[0], n), dtype=np.float32)
    sync_rms = np.zeros(n, dtype=np.float32)
    sync_vocal = np.zeros(n, dtype=np.float32)
    sync_bass = np.zeros(n, dtype=np.float32)
    for b in range(n):
        f0 = int(grid_frames[b])
        f1 = max(f0 + 1, int(grid_frames[b + 1]))
        sync_chroma[:, b] = np.median(chroma[:, f0:f1], axis=1)
        sync_mfcc[:, b] = np.mean(mfcc[:, f0:f1], axis=1)
        sync_rms[b] = float(np.mean(rms[0, f0:f1]))
        sync_vocal[b] = float(np.mean(vocal_ratio[0, f0:f1]))
        sync_bass[b] = float(np.mean(bass_energy[0, f0:f1]))

    unit_starts = grid_times[:n]
    unit_ends = grid_times[1 : n + 1]
    avg_unit = float(np.median(unit_ends - unit_starts))

    # Harmonic + timbral self-similarity matrices
    c_norm = sync_chroma / (np.linalg.norm(sync_chroma, axis=0, keepdims=True) + 1e-8)
    sim_chroma = c_norm.T @ c_norm

    m_centered = sync_mfcc - np.mean(sync_mfcc, axis=1, keepdims=True)
    m_norm = m_centered / (np.linalg.norm(m_centered, axis=0, keepdims=True) + 1e-8)
    sim_mfcc = np.clip(m_norm.T @ m_norm, 0.0, 1.0)

    sim_comb = (0.62 * sim_chroma + 0.38 * sim_mfcc).astype(np.float32)

    # Detect true downbeat phase (beat 1 of each bar) via chord-change novelty + bass/kick accents
    chord_novelty = np.zeros(n, dtype=np.float32)
    chord_novelty[1:] = np.clip(1.0 - np.sum(c_norm[:, :-1] * c_norm[:, 1:], axis=0), 0.0, 2.0)
    downbeat_str = 0.65 * _normalize_01(chord_novelty) + 0.35 * _normalize_01(sync_bass)

    def best_phase(m_beats: int) -> tuple[int, float]:
        means = [float(np.mean(downbeat_str[p::m_beats])) for p in range(m_beats)]
        best_p = int(np.argmax(means))
        others = [v for idx_p, v in enumerate(means) if idx_p != best_p]
        contrast = means[best_p] / (float(np.mean(others)) + 1e-6)
        return best_p, contrast

    meter = 4
    downbeat_phase = 0
    if use_beats:
        p4, c4 = best_phase(4)
        p3, c3 = best_phase(3)
        if c3 > c4 * 1.15:
            meter, downbeat_phase = 3, p3
        else:
            meter, downbeat_phase = 4, p4

    downbeat_times = unit_starts[downbeat_phase::meter].astype(np.float32) if use_beats else unit_starts.astype(np.float32)

    # Section-boundary novelty + rising-energy transition score (Verse -> Chorus entrance!)
    half_w = max(4, 2 * meter)
    sec_nov = _normalize_01(_checkerboard_novelty(sim_comb, half_width=half_w))
    energy_rise = np.zeros(n, dtype=np.float32)
    for i in range(half_w, n - half_w):
        before = float(np.mean(sync_rms[i - half_w : i]))
        after = float(np.mean(sync_rms[i : i + half_w]))
        energy_rise[i] = max(0.0, after - before)
    rise_n = _normalize_01(energy_rise)
    entrance_score = 0.60 * sec_nov + 0.40 * rise_n

    # Strictly musical phrase lengths (8 or 16 bars in 14.5s-25.5s so players get a full recognizable phrase!)
    eff_target = max(target_sec, TARGET_LOOP_SEC)
    if use_beats and avg_unit > 0.1:
        cand_lengths = [
            bars * meter
            for bars in (8, 16)
            if 14.5 <= bars * meter * avg_unit <= MAX_LOOP_SEC and bars * meter < n - meter
        ]
        if not cand_lengths:
            fallback_bars = min((4, 8, 16), key=lambda bars: abs(bars * meter * avg_unit - eff_target))
            cand_lengths = [min(n - 2, fallback_bars * meter)]
    else:
        cand_lengths = [max(8, min(n - 2, int(round(eff_target / max(avg_unit, 0.25)))))]

    best_overall_score = -1.0
    best_range: tuple[float, float] | None = None
    best_curve: tuple[np.ndarray, int] | None = None

    for clip_units in cand_lengths:
        m = n - clip_units + 1
        if m <= 1:
            continue

        # Vectorized diagonal window similarity across combined Chroma+MFCC matrix
        diag_sum = np.zeros((m, m), dtype=np.float32)
        for k in range(clip_units):
            diag_sum += sim_comb[k : k + m, k : k + m]
        diag_mean = diag_sum / float(clip_units)

        rep_score = _distinct_repeat_score(diag_mean, clip_units, max_repeats=3)

        # Harmonic loop-wrap closure (uses pure chroma so loop wraps cleanly onto beat 1 chord)
        wrap_score = np.zeros(m, dtype=np.float32)
        check_len = min(meter, clip_units)
        for i in range(m):
            fwd = 0.0
            bwd = 0.0
            if i + clip_units + check_len <= n:
                fwd = float(np.mean([sim_chroma[i + k, i + clip_units + k] for k in range(check_len)]))
            if i - check_len >= 0:
                bwd = float(np.mean([sim_chroma[i - check_len + k, i + clip_units - check_len + k] for k in range(check_len)]))
            wrap_score[i] = max(0.0, max(fwd, 0.85 * bwd))

        cs_rms = np.concatenate([[0.0], np.cumsum(sync_rms)])
        win_rms = (cs_rms[clip_units : clip_units + m] - cs_rms[:m]) / clip_units

        cs_voc = np.concatenate([[0.0], np.cumsum(sync_vocal)])
        win_voc = (cs_voc[clip_units : clip_units + m] - cs_voc[:m]) / clip_units

        rep_n = _normalize_01(rep_score)
        rms_n = _normalize_01(win_rms)
        voc_n = _normalize_01(win_voc)
        ent_n = entrance_score[:m]

        # Chorus 1 & Chorus 2 position prior: strongly favor 16%-62%, penalize intro & late bridges/outros
        rel_pos = unit_starts[:m] / max(total_sec, 1e-6)
        pos_weight = np.ones(m, dtype=np.float32)
        pos_weight[rel_pos < 0.12] = 0.20
        pos_weight[(rel_pos >= 0.16) & (rel_pos <= 0.62)] = 1.22
        pos_weight[(rel_pos > 0.66) & (rel_pos <= 0.78)] = 0.68
        pos_weight[rel_pos > 0.78] = 0.25

        # Lock starts strictly onto detected bar downbeat (beat 1)
        downbeat_mask = np.full(m, 0.65, dtype=np.float32)
        if use_beats:
            downbeat_mask[downbeat_phase::meter] = 1.0
        else:
            downbeat_mask[:] = 1.0

        est_dur = clip_units * avg_unit
        dur_pref = math.exp(-(((est_dur - eff_target) / 7.5) ** 2))

        combined = (
            (0.30 * rep_n + 0.34 * rms_n + 0.16 * ent_n + 0.12 * wrap_score + 0.08 * voc_n)
            * pos_weight
            * downbeat_mask
            * dur_pref
        )
        cand_i = int(np.argmax(combined))
        cand_score = float(combined[cand_i])
        if cand_score > best_overall_score:
            best_overall_score = cand_score
            s_t = float(unit_starts[cand_i])
            e_t = float(unit_ends[min(n - 1, cand_i + clip_units - 1)])
            best_range = (s_t, e_t)
            best_curve = (combined, clip_units)

    if best_range is None or best_curve is None:
        start = max(0.0, total_sec * 0.25)
        return [(round(start, 4), round(min(total_sec, start + target_sec), 4), bpm)], downbeat_times

    # Candidate #1 is finalized immediately with exact meter-aware beat-locked period
    c1 = _finalize_candidate(stereo, sr, best_range[0], best_range[1], bpm, target_sec, meter_hint=meter)
    candidates: list[tuple[float, float, int]] = [c1]

    # Collect distinct non-overlapping fallback sections via greedy NMS (refined lazily only if #1 lacks vocals)
    if max_candidates > 1:
        curve, c_units = best_curve
        scores = curve.copy()
        min_sep = max(1, int(round(0.85 * c_units)))
        top_i = int(np.argmax(scores))
        scores[max(0, top_i - min_sep) : min(len(scores), top_i + min_sep + 1)] = -1.0
        for _ in range(max_candidates - 1):
            nxt_i = int(np.argmax(scores))
            if float(scores[nxt_i]) <= 0.0:
                break
            s_t = float(unit_starts[nxt_i])
            e_t = float(unit_ends[min(n - 1, nxt_i + c_units - 1)])
            candidates.append((round(s_t, 4), round(e_t, 4), bpm))
            scores[max(0, nxt_i - min_sep) : min(len(scores), nxt_i + min_sep + 1)] = -1.0

    return candidates, downbeat_times


def detect_best_segment(
    stereo: np.ndarray,
    sr: int,
    target_sec: float = 16.0,
) -> tuple[float, float, int]:
    """Find the most recognizable, seamlessly loopable chorus aligned to true downbeats."""
    cands, _ = detect_candidate_segments(stereo, sr, target_sec=target_sec, max_candidates=1)
    return cands[0]


def _estimate_exact_comb_bpm(oenv: np.ndarray, fps: float, meter_hint: int = 4) -> tuple[float, np.ndarray]:
    """Measure exact local beat period T_beat (<0.5 ms precision) via multi-bar harmonic comb autocorrelation."""
    n_f = len(oenv)
    o_z = oenv - float(np.mean(oenv))
    fft_len = 1 << (2 * n_f - 1).bit_length()
    F = np.fft.rfft(o_z, n=fft_len)
    ac_raw = np.fft.irfft(F * np.conj(F), n=fft_len)[:n_f]
    sq_cs = np.concatenate([[0.0], np.cumsum(o_z**2)])
    lags = np.arange(n_f)
    ac = ac_raw / np.sqrt(np.maximum(sq_cs[n_f - lags] * (sq_cs[n_f] - sq_cs[lags]), 1e-12))

    min_b, max_b = int(round(0.349 * fps)), int(round(0.882 * fps))  # 68..172 BPM
    best_comb, best_b_lag = -1e9, float(min_b)
    mults = (1, 2, 4, 8, 16) if meter_hint == 4 else (1, 2, 3, 6, 12)
    weights = (0.15, 0.20, 0.25, 0.22, 0.18)
    for b_lag in range(min_b, max_b + 1):
        sc = 0.0
        wsum = 0.0
        for m, w in zip(mults, weights):
            idx = m * b_lag
            if idx + 2 < n_f - int(2.0 * fps):
                rad = 0 if m <= 2 else (1 if m <= 4 else 2)
                sc += w * float(np.max(ac[idx - rad : idx + rad + 1]))
                wsum += w
        if wsum > 0:
            cand_bpm = 60.0 * fps / b_lag
            prior = 1.0 - 0.08 * (((cand_bpm - 116.0) / 55.0) ** 2)
            val = (sc / wsum) * prior
            if val > best_comb:
                best_comb = val
                best_b_lag = float(b_lag)

    t_beat = best_b_lag / fps
    for m_ref in (16, 8, 4):
        idx_c = int(round(m_ref * best_b_lag))
        rad = max(3, int(round(0.04 * m_ref * fps)))
        lo_r, hi_r = max(2, idx_c - rad), min(n_f - int(2.0 * fps) - 2, idx_c + rad)
        if hi_r > lo_r + 2:
            pk = lo_r + int(np.argmax(ac[lo_r : hi_r + 1]))
            if float(ac[pk]) > 0.28 and 1 <= pk < n_f - 1:
                y0, y1, y2 = float(ac[pk - 1]), float(ac[pk]), float(ac[pk + 1])
                denom = y0 - 2.0 * y1 + y2
                delta = max(-0.5, min(0.5, 0.5 * (y0 - y2) / denom)) if abs(denom) > 1e-9 else 0.0
                t_beat = ((pk + delta) / fps) / float(m_ref)
                break

    return 60.0 / max(t_beat, 1e-4), ac


def find_exact_local_loop(
    stereo: np.ndarray,
    sr: int,
    approx_start_sec: float,
    approx_dur_sec: float,
    target_sec: float = TARGET_LOOP_SEC,
    meter_hint: int = 4,
) -> tuple[float, float, int]:
    """Find an exact 8-bar / 16-bar beat-locked loop via harmonic-comb tempo + locked Viterbi tracking.

    Combines multi-bar comb BPM estimation (immune to 4:3 / 2x octave confusion) with tight
    Viterbi dynamic-programming beat tracking (tightness=400, 5.8 ms resolution) so live human
    drummer drift (ritardando/accelerando) is tracked seamlessly while strictly locking to
    musical power-of-2 bar multiples (32/64/16 beats in 4/4, 24/48 in 3/4) in [15..28.5s].
    """
    total_sec = len(stereo) / sr
    win_start = max(0.0, approx_start_sec - 3.0)
    win_end = min(total_sec, approx_start_sec + 38.0)
    if win_end - win_start < 14.0:
        return approx_start_sec, min(total_sec, approx_start_sec + approx_dur_sec), 0

    seg = stereo[int(win_start * sr) : int(win_end * sr)].mean(axis=1)
    sr_a = 22050
    hop = 128  # 5.8 ms precision
    fps = sr_a / float(hop)
    seg22 = librosa.resample(seg, orig_sr=sr, target_sr=sr_a)

    oenv = librosa.onset.onset_strength(y=seg22, sr=sr_a, hop_length=hop)
    chroma = librosa.feature.chroma_cqt(y=seg22, sr=sr_a, hop_length=hop * 2)
    chroma_n = chroma / (np.linalg.norm(chroma, axis=0, keepdims=True) + 1e-8)
    n_f = len(oenv)
    if n_f < int(10.0 * fps):
        return approx_start_sec, min(total_sec, approx_start_sec + approx_dur_sec), 0

    eff_bpm, ac = _estimate_exact_comb_bpm(oenv, fps, meter_hint=meter_hint)
    t_beat = 60.0 / max(eff_bpm, 1.0)

    # Locked Viterbi beat tracker at exact comb BPM: tracks live drummer drift with zero offbeat flip
    _, b_frames = librosa.beat.beat_track(
        onset_envelope=oenv, sr=sr_a, hop_length=hop, bpm=eff_bpm, tightness=400, trim=False
    )
    b_times = win_start + librosa.frames_to_time(b_frames, sr=sr_a, hop_length=hop)
    if len(b_times) < 20:
        fallback_dur = min(max(0.0, total_sec - approx_start_sec - 0.5), 32.0 * t_beat)
        return approx_start_sec, min(total_sec, approx_start_sec + fallback_dur), int(round(eff_bpm))

    b0 = int(np.argmin(np.abs(b_times - approx_start_sec)))
    s_t = float(b_times[b0])

    n_c = chroma_n.shape[1]
    fps_c = fps / 2.0
    f0_c = int(round((s_t - win_start) * fps_c))

    def _eval_k(k_beats: int) -> tuple[float, float, float, int, float, float, float] | None:
        if b0 + k_beats >= len(b_times):
            return None
        e_t = float(b_times[b0 + k_beats])
        dur = e_t - s_t
        idx_k = int(round(dur * fps))
        oc = float(np.max(ac[max(1, idx_k - 4) : min(n_f - 1, idx_k + 5)])) if idx_k < n_f - 5 else 0.35
        f1_c = int(round((e_t - win_start) * fps_c))
        w4 = max(6, int(round(4 * t_beat * fps_c)))
        if 0 <= f0_c and f1_c + w4 <= n_c:
            cc = float(np.mean(np.sum(chroma_n[:, f0_c : f0_c + w4] * chroma_n[:, f1_c : f1_c + w4], axis=0)))
        else:
            lag_c = max(1, min(n_c - 4, int(round(dur * fps_c))))
            cc = float(np.mean(np.sum(chroma_n[:, :-lag_c] * chroma_n[:, lag_c:], axis=0)))
        return (0.55 * max(0.0, oc) + 0.45 * max(0.0, cc), s_t, e_t, k_beats, dur, oc, cc)

    primary_ks = (24, 48) if meter_hint == 3 else (32, 64, 16)
    alt_ks = (32, 64) if meter_hint == 3 else (24, 48)

    prim = [r for k in primary_ks if (r := _eval_k(k)) is not None and 13.0 <= r[4] <= 28.5]
    best = (
        max(prim, key=lambda r: r[0] * (1.25 if MIN_LOOP_SEC <= r[4] <= MAX_LOOP_SEC else (1.05 if r[4] <= 28.5 else 0.78)))
        if prim
        else None
    )

    # Only pick 24/48 on a 4/4 track if it decisively rescues a 4:3 tempo alias (>1.25x wrap closure)
    alts = [r for k in alt_ks if (r := _eval_k(k)) is not None and MIN_LOOP_SEC <= r[4] <= MAX_LOOP_SEC]
    if alts:
        best_alt = max(alts, key=lambda r: r[0])
        if best is None or (best_alt[0] > best[0] * 1.25 and best_alt[5] > best[5] + 0.14):
            best = best_alt

    if best is None:
        all_r = [r for k in (32, 64, 24, 48, 16) if (r := _eval_k(k)) is not None]
        if all_r:
            best = min(all_r, key=lambda r: abs(r[4] - target_sec))
        else:
            return s_t, min(total_sec, s_t + approx_dur_sec), int(round(eff_bpm))

    _, best_s_sec, best_e_sec, _, _, _, _ = best
    return best_s_sec, min(total_sec, best_e_sec), int(round(eff_bpm))


def refine_loop_boundaries(
    stereo: np.ndarray,
    sr: int,
    start_sec: float,
    end_sec: float,
    max_shift_ms: int = 22,
    snap_start: bool = True,
) -> tuple[float, float]:
    """Tight 1 ms rhythmic template phase-lock (zero vocal drift, zero off-beat stumble)."""
    total_sec = len(stereo) / sr
    if total_sec < 8.0 or end_sec - start_sec < 6.0:
        return start_sec, end_sec

    mono = stereo.mean(axis=1)
    hop = max(1, int(round(sr * 0.001)))  # 1 ms resolution (44 samples @ 44.1 kHz)
    n_frames = len(mono) // hop
    if n_frames < 1000:
        return start_sec, end_sec

    rms_1ms = np.sqrt(np.mean(mono[: n_frames * hop].reshape(n_frames, hop) ** 2, axis=1) + 1e-12)
    pos_flux = np.maximum(0.0, np.diff(rms_1ms, prepend=rms_1ms[0]))
    env = 0.45 * _normalize_01(rms_1ms) + 0.55 * _normalize_01(pos_flux)

    # 1. Optional micro-snap of start_sec onto attack foot (-3 ms) within +-18 ms
    if snap_start:
        s_idx = int(round(start_sec * sr / hop))
        lo_s = max(3, s_idx - 18)
        hi_s = min(n_frames - 3, s_idx + 18)
        local_flux = pos_flux[lo_s:hi_s]
        if len(local_flux) > 0:
            med = float(np.median(local_flux)) + 1e-8
            pk_rel = int(np.argmax(local_flux))
            if float(local_flux[pk_rel]) > 2.2 * med:
                snapped_s = max(0, lo_s + pk_rel - 3)
                delta_s = snapped_s * hop / sr - start_sec
                start_sec += delta_s
                end_sec = min(total_sec, end_sec + delta_s)

    # 2. Strict template-only phase-lock of end_sec within +-max_shift_ms (requires genuine corr > 0.35!)
    s_idx = int(round(start_sec * sr / hop))
    e_idx = int(round(end_sec * sr / hop))
    pre_f, post_f = 150, 900  # 1.05s template covering ~2 full beats
    max_shift = max(5, int(max_shift_ms))

    if s_idx - pre_f >= 0 and s_idx + post_f <= n_frames and e_idx - pre_f - max_shift >= 0 and e_idx + post_f + max_shift <= n_frames:
        tpl = env[s_idx - pre_f : s_idx + post_f]
        tpl_z = tpl - float(np.mean(tpl))
        tpl_norm = float(np.linalg.norm(tpl_z)) + 1e-8

        best_score = -1e9
        best_shift = 0
        best_corr = 0.0
        for d in range(-max_shift, max_shift + 1):
            cand = env[e_idx + d - pre_f : e_idx + d + post_f]
            cand_z = cand - float(np.mean(cand))
            corr = float(np.dot(tpl_z, cand_z)) / (tpl_norm * (float(np.linalg.norm(cand_z)) + 1e-8))
            score = corr - 0.08 * ((d / float(max_shift)) ** 2)
            if score > best_score:
                best_score = score
                best_shift = d
                best_corr = corr

        if best_corr > 0.35:
            end_sec = min(total_sec, (e_idx + best_shift) * hop / sr)

    return start_sec, end_sec


def _measure_loop_seam_err_sec(
    audio: np.ndarray,
    sr: int,
    start_sec: float,
    end_sec: float,
    bpm: float,
) -> float:
    """Measure exact rhythmic beat-interval error (seconds) across the wrap of a doubled loop.

    Builds `[core, core]` in RAM, tracks beats with locked Viterbi (5.8 ms hop, tightness=400),
    and returns `seam_ibi - median_ibi`:
      - ~0 ms  : invisible metronome-locked seam
      - < 0 ms : loop cut slightly too short (increase end_sec by -err)
      - > 0 ms : loop ran slightly too long (decrease end_sec by err)
    """
    i0, i1 = int(round(start_sec * sr)), int(round(end_sec * sr))
    if i0 < 0 or i1 > len(audio) or (i1 - i0) < sr * 4:
        return 0.0
    core = audio[i0:i1].mean(axis=1) if audio.ndim == 2 else audio[i0:i1]
    dur = len(core) / float(sr)
    dbl = np.concatenate([core, core])
    d22 = librosa.resample(dbl, orig_sr=sr, target_sr=22050)
    hop = 128  # 5.8 ms
    oe = librosa.onset.onset_strength(y=d22, sr=22050, hop_length=hop)
    lock_bpm = float(bpm) if 68.0 <= bpm <= 175.0 else 110.0
    _, bts = librosa.beat.beat_track(
        onset_envelope=oe, sr=22050, hop_length=hop, bpm=lock_bpm, tightness=400, trim=False
    )
    bt = librosa.frames_to_time(bts, sr=22050, hop_length=hop)
    if len(bt) < 6:
        return 0.0
    med_ibi = float(np.median(np.diff(bt)))
    si = int(np.searchsorted(bt, dur))
    if 0 < si < len(bt):
        err = float(bt[si] - bt[si - 1]) - med_ibi
        if abs(err) <= 0.38 * med_ibi:
            return err
    return 0.0


def _retrocheck_loop_seam(
    audio: np.ndarray,
    sr: int,
    start_sec: float,
    end_sec: float,
    bpm: float,
) -> tuple[float, float]:
    """Closed-loop self-verification: iteratively correct end_sec until seam error <= 8 ms."""
    max_s = len(audio) / float(sr) - 0.05
    best_e = min(max_s, end_sec)
    best_err = _measure_loop_seam_err_sec(audio, sr, start_sec, best_e, bpm)
    for _ in range(3):
        if abs(best_err) <= 0.008:
            break
        cand_e = min(max_s, max(start_sec + 6.0, best_e - best_err))
        cand_err = _measure_loop_seam_err_sec(audio, sr, start_sec, cand_e, bpm)
        if abs(cand_err) < abs(best_err):
            best_e, best_err = cand_e, cand_err
            continue
        # Damped half-step fallback in case beat tracker straddled a 5.8 ms frame boundary
        cand_e2 = min(max_s, max(start_sec + 6.0, best_e - 0.5 * best_err))
        cand_err2 = _measure_loop_seam_err_sec(audio, sr, start_sec, cand_e2, bpm)
        if abs(cand_err2) < abs(best_err):
            best_e, best_err = cand_e2, cand_err2
        else:
            break
    return best_e, round(best_err * 1000.0, 1)


def refine_loop_on_clean_inst(
    inst_wide: np.ndarray,
    sr: int,
    wide_start: float,
    start_sec: float,
    end_sec: float,
    bpm: int,
) -> tuple[float, float, float]:
    """Vocal-free post-Stage-1 micro beat-lock + closed-loop seam retro-check on pure instrumental.

    1. Runs locked Viterbi (tightness=400, 5.8 ms) on pure vocal-free `inst_wide` to snap start & end
       to exact instrumental beats within +-110 ms.
    2. Runs tight +-22 ms 1 ms template correlation lock.
    3. Runs closed-loop doubled-loop retro-check (`_retrocheck_loop_seam`) to drive seam error <= 8 ms!
    """
    wide_dur = len(inst_wide) / float(sr)
    rel_s = start_sec - wide_start
    rel_e = end_sec - wide_start
    if rel_s < 0.5 or rel_e > wide_dur - 0.5 or rel_e - rel_s < 6.0:
        return start_sec, end_sec, 0.0

    mono_i = inst_wide.mean(axis=1)
    sr_a = 22050
    hop = 128  # 5.8 ms
    fps = sr_a / float(hop)
    i22 = librosa.resample(mono_i, orig_sr=sr, target_sr=sr_a)
    oenv = librosa.onset.onset_strength(y=i22, sr=sr_a, hop_length=hop)
    if len(oenv) < int(8.0 * fps):
        return start_sec, end_sec, 0.0

    inst_bpm, _ = _estimate_exact_comb_bpm(oenv, fps, meter_hint=4)
    lock_bpm = float(bpm) if (68 <= bpm <= 175 and abs(inst_bpm - bpm) / max(bpm, 1) > 0.12) else inst_bpm
    _, b_frames = librosa.beat.beat_track(
        onset_envelope=oenv, sr=sr_a, hop_length=hop, bpm=lock_bpm, tightness=400, trim=False
    )
    b_rel = librosa.frames_to_time(b_frames, sr=sr_a, hop_length=hop)
    if len(b_rel) >= 12:
        i0 = int(np.argmin(np.abs(b_rel - rel_s)))
        i1 = int(np.argmin(np.abs(b_rel - rel_e)))
        ds = float(b_rel[i0]) - rel_s
        de = float(b_rel[i1]) - rel_e
        if abs(ds) <= 0.11 and abs(de) <= 0.11 and (i1 - i0) >= 12 and ((i1 - i0) % 4 == 0 or (i1 - i0) % 3 == 0):
            rel_s = float(b_rel[i0])
            rel_e = float(b_rel[i1])

    rel_s, rel_e = refine_loop_boundaries(inst_wide, sr, rel_s, rel_e, max_shift_ms=22, snap_start=True)
    rel_e, seam_err_ms = _retrocheck_loop_seam(inst_wide, sr, rel_s, rel_e, lock_bpm)
    return round(wide_start + rel_s, 4), round(wide_start + rel_e, 4), seam_err_ms


def wrap_loop_margins(loop: np.ndarray, sr: int, margin_sec: float = LOOP_MARGIN_SEC) -> tuple[np.ndarray, float]:
    """Pad cyclic margins [loop[-m:], loop, loop[:m]] so AAC priming & MDCT edge effects never touch loop points."""
    m = min(len(loop) // 4, int(round(sr * margin_sec)))
    if m < 1024:
        return loop, 0.0
    wrapped = np.concatenate([loop[-m:], loop, loop[:m]], axis=0)
    return wrapped, round(m / float(sr), 6)


def align_loop_to_vocal_phrases(
    vocals_wide: np.ndarray,
    sr: int,
    rel_start_sec: float,
    loop_dur_sec: float,
    max_back_sec: float = PICKUP_SEARCH_SEC,
) -> float:
    """Shift BOTH loop endpoints backwards slightly (<= 0, pickup/anacrusis ONLY) when Beat 1
    genuinely chops through the MIDDLE of an active vocal syllable (loud BOTH immediately before
    and immediately after the cut) and a clean silent breath sits right before it.

    Leaves clean on-beat chorus entrances (silent before Beat 1, loud after Beat 1) 100% locked
    to Beat 1! Because (end - start) stays bit-identical to the exact loop period T, the
    instrumental groove stays 100% locked while pickup lyrics (e.g. La Grenade) don't get cut.
    """
    mono = vocals_wide.mean(axis=1) if vocals_wide.ndim == 2 else vocals_wide
    hop = max(1, int(round(sr * 0.020)))  # 20 ms frames
    n_frames = len(mono) // hop
    if n_frames < 50:
        return 0.0

    rms = np.sqrt(np.mean(mono[: n_frames * hop].reshape(n_frames, hop) ** 2, axis=1) + 1e-12)
    ref_level = float(np.percentile(rms, 90))
    if ref_level < 0.015:
        return 0.0

    norm_rms = np.clip(rms / ref_level, 0.0, 2.0)

    # Trigger ONLY on genuine mid-syllable cut: min(energy BEFORE cut, energy AFTER cut).
    # Clean on-beat entrances have pre ~ 0 -> trigger ~ 0 -> NEVER pulled off Beat 1!
    half = 3  # 60 ms each side
    cut_e = np.zeros(n_frames, dtype=np.float32)
    breath_e = np.zeros(n_frames, dtype=np.float32)
    for i in range(half, n_frames - half):
        pre = norm_rms[i - half : i]
        post = norm_rms[i : i + half]
        pre_e = float(0.55 * np.mean(pre) + 0.45 * np.max(pre))
        post_e = float(0.55 * np.mean(post) + 0.45 * np.max(post))
        cut_e[i] = min(pre_e, post_e)
        seg = norm_rms[i - half : i + half + 1]
        breath_e[i] = float(0.55 * np.mean(seg) + 0.45 * np.max(seg))

    s0 = int(round(rel_start_sec * sr / hop))
    L = int(round(loop_dur_sec * sr / hop))
    if s0 < 0 or s0 + L >= n_frames:
        return 0.0

    orig_cut = max(float(cut_e[s0]), float(cut_e[s0 + L]))
    # Only intervene when Beat 1 / end genuinely slices right through loud singing!
    if orig_cut < 0.78:
        return 0.0

    orig_sum = float(breath_e[s0]) + 1.25 * float(breath_e[s0 + L])
    min_s = max(int(round(0.25 * sr / hop)), s0 - int(round(max_back_sec * sr / hop)))
    if min_s >= s0:
        return 0.0

    best_cost = orig_sum
    best_raw = orig_sum
    best_s = s0
    for s in range(s0, min_s - 1, -1):
        e = s + L
        raw_sum = float(breath_e[s]) + 1.25 * float(breath_e[e])
        shift_sec = (s0 - s) * hop / sr
        cost = raw_sum + 0.04 * shift_sec
        if cost < best_cost:
            best_cost = cost
            best_raw = raw_sum
            best_s = s

    if best_s == s0 or (orig_sum - best_raw) < 0.42 * orig_sum:
        return 0.0

    return round((best_s - s0) * hop / sr, 4)


def make_seamless_loop(
    padded_audio: np.ndarray,
    trim_left: int,
    exact_len: int,
    sr: int,
    xfade_ms: float = 40.0,
) -> tuple[np.ndarray, bool]:
    """Weld loop tail seamlessly into pre-head via constant-power crossfade.

    Blends the last xfade_ms of the loop with the xfade_ms immediately BEFORE start_sec:
      - Beat 1 at sample 0 stays 100% crisp and untouched on first playback.
      - Sample -1 -> Sample 0 becomes literally audio[start-1] -> audio[start] (zero click, zero volume dip).
    """
    end = trim_left + exact_len
    if end > len(padded_audio):
        padded_audio = np.pad(padded_audio, ((0, end - len(padded_audio)), (0, 0)))
    loop = padded_audio[trim_left:end].astype(np.float32, copy=True)

    xf = min(trim_left, exact_len // 12, int(round(sr * xfade_ms / 1000.0)))
    if xf < 16:
        return loop, False

    pre_head = padded_audio[trim_left - xf : trim_left].astype(np.float32)
    t = np.linspace(0.0, math.pi / 2.0, xf, dtype=np.float32)[:, None]
    loop[-xf:] = loop[-xf:] * np.cos(t) + pre_head * np.sin(t)
    return loop, True


def map_stem_name(filename: str) -> str | None:
    low = filename.lower()
    for stem in ("vocals", "instrumental", "drums", "bass", "guitar", "piano", "other"):
        if f"({stem})" in low or f"_{stem}." in low or low.startswith(f"{stem}."):
            return stem
    return None


def analyze_stem(stem: np.ndarray, full_rms: float, sr: int) -> dict[str, float]:
    rms = float(np.sqrt(np.mean(stem**2)) + 1e-9)
    rel_db = 20.0 * math.log10(rms / max(full_rms, 1e-9))

    win = max(1, int(sr * 0.25))
    n_wins = max(1, len(stem) // win)
    trimmed = stem[: n_wins * win].reshape(n_wins, win, -1)
    win_rms = np.sqrt(np.mean(trimmed**2, axis=(1, 2)) + 1e-12)
    floor = max(full_rms * (10.0 ** (-32.0 / 20.0)), 10.0 ** (-48.0 / 20.0))
    active_frac = float(np.mean(win_rms >= floor))
    return {"rms": rms, "rel_db": round(rel_db, 2), "active_frac": round(active_frac, 3)}


def select_and_order_stems(
    stems: dict[str, np.ndarray],
    full_clip: np.ndarray,
    sr: int,
    custom_order: list[str] | None = None,
    clean_inst: np.ndarray | None = None,
) -> tuple[list[str], dict[str, dict[str, float]]]:
    """Keep only prominent, cleanly separated instruments and order progressively.

    When clean_inst is provided (2-stage separation), `other` is evaluated as the EXACT
    mathematical residual `clean_inst - sum(kept_dedicated_stems)` so zero frequencies are
    ever shredded or dropped.
    """
    full_rms = float(np.sqrt(np.mean(full_clip**2)) + 1e-9)
    inst_rms = float(np.sqrt(np.mean(clean_inst**2)) + 1e-9) if clean_inst is not None else full_rms
    stats = {name: analyze_stem(arr, full_rms, sr) for name, arr in stems.items()}

    if custom_order:
        valid = [s for s in custom_order if s in stems]
        if valid:
            return valid, stats

    dedicated_active: list[str] = []
    for name in ("drums", "bass", "guitar", "piano"):
        if name not in stems:
            continue
        st = stats[name]
        th = STEM_THRESHOLDS[name]
        inst_rel_db = 20.0 * math.log10(st["rms"] / max(inst_rms, 1e-9))
        # Strong acoustic instrument (e.g. piano chords >= -14 dB) needs less continuous duty cycle than quiet bleed
        strong_acoustic = name in ("guitar", "piano") and st["rel_db"] >= -14.0 and st["active_frac"] >= 0.55
        # Upfront-vocal mixes (chanson/acoustic pop) compress instrumental dB vs full mix: evaluate drums/bass vs clean_inst too
        loud_voc_drums = name == "drums" and inst_rel_db >= -16.0 and st["rel_db"] >= -22.5 and st["active_frac"] >= 0.45
        loud_voc_bass = name == "bass" and inst_rel_db >= -14.5 and st["rel_db"] >= -19.5 and st["active_frac"] >= 0.75
        if strong_acoustic or loud_voc_drums or loud_voc_bass or (st["rel_db"] >= th["rel_db"] and st["active_frac"] >= th["active_frac"]):
            dedicated_active.append(name)

    # For synth-heavy 4-step songs (e.g. Envole-moi) where guitar & piano are individually ~-20 dB
    # but together form a real clean accompaniment layer (>= -18.5 dB, active >= 0.80), merge them cleanly!
    if "guitar" not in dedicated_active and "piano" not in dedicated_active and "guitar" in stems and "piano" in stems:
        kg_arr = stems["guitar"].astype(np.float32) + stems["piano"].astype(np.float32)
        kg_stats = analyze_stem(kg_arr, full_rms, sr)
        if kg_stats["rel_db"] >= -18.5 and kg_stats["active_frac"] >= 0.80:
            stats["keys_guitar"] = kg_stats
            dedicated_active.append("keys_guitar")

    # Evaluate residual `other` = clean_inst - sum(dedicated_active) if 2-stage instrumental is available
    active = list(dedicated_active)
    if clean_inst is not None:
        rem = clean_inst.astype(np.float64)
        for name in dedicated_active:
            if name == "keys_guitar":
                rem -= stems["guitar"].astype(np.float64) + stems["piano"].astype(np.float64)
            else:
                rem -= stems[name].astype(np.float64)
        rem_stats = analyze_stem(rem.astype(np.float32), full_rms, sr)
        stats["other"] = rem_stats
        th_o = STEM_THRESHOLDS["other"]
        if rem_stats["rel_db"] >= th_o["rel_db"] and rem_stats["active_frac"] >= th_o["active_frac"]:
            active.append("other")
    elif "other" in stems:
        st_o = stats["other"]
        th_o = STEM_THRESHOLDS["other"]
        if st_o["rel_db"] >= th_o["rel_db"] and st_o["active_frac"] >= th_o["active_frac"]:
            active.append("other")

    if "vocals" in stems:
        st_v = stats["vocals"]
        th_v = STEM_THRESHOLDS["vocals"]
        if st_v["rel_db"] >= th_v["rel_db"] and st_v["active_frac"] >= th_v["active_frac"]:
            active.append("vocals")

    # Guarantee at least 1 instrumental bed + vocals (2 playable steps minimum)
    inst_active = [s for s in active if s != "vocals"]
    if not inst_active:
        best_inst = max(
            (k for k in stems if k != "vocals"),
            key=lambda k: stats[k]["rms"],
            default=None,
        )
        if best_inst:
            active.append(best_inst)
    if "vocals" in stems and "vocals" not in active and len(active) < 2:
        # Never force a ghost silent "Voix" step onto genuinely instrumental tracks
        if stats["vocals"]["rel_db"] >= -22.0 and stats["vocals"]["active_frac"] >= 0.12:
            active.append("vocals")
        else:
            other_insts = [k for k in stems if k != "vocals" and k not in active and stats[k]["rel_db"] >= -24.0]
            if other_insts:
                active.append(max(other_insts, key=lambda k: stats[k]["rms"]))

    # Cap at MAX_STEPS (5 = Bandle sweet spot):
    # If both guitar & piano qualified as moderate complementary rhythm layers (< -14.5 dB and
    # within 3.5 dB of each other), merge them into a richer `keys_guitar` step instead of dropping one.
    # Otherwise drop the weakest melodic stem so it folds seamlessly into `other`.
    while len(active) > MAX_STEPS:
        if (
            "guitar" in active
            and "piano" in active
            and stats["guitar"]["rel_db"] < -14.5
            and stats["piano"]["rel_db"] < -14.5
            and abs(stats["guitar"]["rel_db"] - stats["piano"]["rel_db"]) <= 3.5
        ):
            kg_arr = stems["guitar"].astype(np.float32) + stems["piano"].astype(np.float32)
            stats["keys_guitar"] = analyze_stem(kg_arr, full_rms, sr)
            active.remove("guitar")
            active.remove("piano")
            active.append("keys_guitar")
            continue

        droppable = [s for s in ("guitar", "piano", "keys_guitar") if s in active]
        if not droppable:
            break
        weakest = min(droppable, key=lambda s: stats[s]["rms"])
        active.remove(weakest)
        if clean_inst is not None and "other" in active:
            rem = clean_inst.astype(np.float64)
            for name in active:
                if name in ("other", "vocals"):
                    continue
                if name == "keys_guitar":
                    rem -= stems["guitar"].astype(np.float64) + stems["piano"].astype(np.float64)
                else:
                    rem -= stems[name].astype(np.float64)
            stats["other"] = analyze_stem(rem.astype(np.float32), full_rms, sr)

    # Smart progressive reveal order: drums -> bass -> harmonic layers (quietest to dominant lead) -> vocals
    ordered: list[str] = []
    for early in ("drums", "bass"):
        if early in active:
            ordered.append(early)

    harmonic = [s for s in ("keys_guitar", "other", "guitar", "piano") if s in active]
    harmonic.sort(key=lambda s: stats[s]["rms"])
    ordered.extend(harmonic)

    if "vocals" in active:
        ordered.append("vocals")

    return ordered, stats


def apply_fades(audio: np.ndarray, sr: int, fade_in_ms: float = 8.0, fade_out_ms: float = 12.0) -> np.ndarray:
    """Micro zero-click loop splice fades (no audible volume dip across the loop boundary)."""
    out = audio.astype(np.float32, copy=True)
    n = len(out)
    fi = min(n // 8, int(sr * fade_in_ms / 1000.0))
    fo = min(n // 8, int(sr * fade_out_ms / 1000.0))
    if fi > 1:
        ramp = np.linspace(0.0, 1.0, fi, dtype=np.float32)[:, None]
        out[:fi] *= ramp
    if fo > 1:
        ramp = np.linspace(1.0, 0.0, fo, dtype=np.float32)[:, None]
        out[-fo:] *= ramp
    return out


def subsonic_clean(audio: np.ndarray, sr: int, cutoff_hz: float = 25.0) -> np.ndarray:
    """Zero-phase 4th-order Butterworth high-pass removing DC drift and <25 Hz sub-rumble.

    Keeps 100% of musical bass (>=30 Hz) intact while tightening subwoofer headroom in car audio.
    """
    if len(audio) < 64:
        return audio.astype(np.float32, copy=True)
    sos = butter(4, cutoff_hz / (0.5 * sr), btype="highpass", output="sos")
    return sosfiltfilt(sos, audio.astype(np.float64), axis=0).astype(np.float32)


def soft_limit(audio: np.ndarray, knee: float = 0.80, ceiling: float = 0.85) -> np.ndarray:
    """Sample-exact micro safety ceiling (belt-and-suspenders after lookahead limiting)."""
    out = audio.astype(np.float32, copy=True)
    mag = np.abs(out)
    over = mag > knee
    if np.any(over):
        out[over] = np.sign(out[over]) * (
            knee + (ceiling - knee) * np.tanh((mag[over] - knee) / (ceiling - knee))
        )
    return out


def transparent_limit(
    audio: np.ndarray,
    sr: int,
    threshold: float = 0.76,
    ceiling: float = 0.85,
    lookahead_ms: float = 4.0,
    release_ms: float = 40.0,
) -> np.ndarray:
    """Sample-exact stereo-linked lookahead limiter (zero odd-harmonic wave-shaping fuzz).

    Holds peaks over a +-4 ms lookahead window, ramps gain smoothly before each transient
    so drum/guitar attacks stay crisp with zero distortion, and preserves stereo imaging.
    """
    out = audio.astype(np.float32, copy=True)
    peak_env = np.max(np.abs(out), axis=1) if out.ndim == 2 else np.abs(out)
    if peak_env.size == 0 or float(np.max(peak_env)) <= threshold:
        return out

    la = max(3, int(round(sr * lookahead_ms / 1000.0)))
    rel_win = max(la * 2, int(round(sr * release_ms / 1000.0)))
    held = maximum_filter1d(peak_env, size=2 * la + 1, mode="nearest")
    req_gain = np.where(held > threshold, threshold / np.maximum(held, 1e-9), 1.0).astype(np.float32)
    attack_gain = uniform_filter1d(req_gain, size=la, mode="nearest")
    release_gain = uniform_filter1d(attack_gain, size=rel_win, mode="nearest")
    gain = np.minimum(attack_gain, release_gain)

    if out.ndim == 2:
        out *= gain[:, None]
    else:
        out *= gain
    return soft_limit(out, knee=ceiling - 0.05, ceiling=ceiling)


def ensemble_max_spec(a: np.ndarray, b: np.ndarray, n_fft: int = 2048, hop_length: int = 512) -> np.ndarray:
    """Complex STFT max-magnitude ensemble (UVR max_spec) preserving exact sample length.

    Combines Mel-Band RoFormer and Band-Split RoFormer instrumentals by selecting the fuller
    complex TF bin at each (freq, time) cell — eliminating notches and uncorrelated phase errors.
    """
    n = min(len(a), len(b))
    out = np.empty((n, a.shape[1]), dtype=np.float32)
    for ch in range(a.shape[1]):
        sa = librosa.stft(a[:n, ch], n_fft=n_fft, hop_length=hop_length)
        sb = librosa.stft(b[:n, ch], n_fft=n_fft, hop_length=hop_length)
        s_max = np.where(np.abs(sa) >= np.abs(sb), sa, sb)
        out[:, ch] = librosa.istft(s_max, n_fft=n_fft, hop_length=hop_length, length=n)
    return out


def assess_source_quality(stereo: np.ndarray, sr: int) -> str | None:
    """Detect low-pass filtered / muffled source rips (severe <8 kHz or low-bitrate <12 kHz)."""
    n = len(stereo)
    # Sample up to 20s from the middle of the track for speed
    mid_start = max(0, n // 2 - sr * 10)
    seg = stereo[mid_start : min(n, mid_start + sr * 20)].mean(axis=1)
    if len(seg) < sr:
        return None
    spec = np.abs(np.fft.rfft(seg)) ** 2
    freqs = np.fft.rfftfreq(len(seg), 1.0 / sr)
    mid_pow = float(np.mean(spec[(freqs >= 500.0) & (freqs < 4000.0)]) + 1e-12)
    hf_pow = float(np.mean(spec[(freqs >= 8000.0) & (freqs < 12000.0)]) + 1e-12)
    hf_db = 10.0 * math.log10(hf_pow / mid_pow)
    if hf_db < -42.0:
        return f"Source très sourde (coupure <8 kHz, {hf_db:.0f} dB) — à retélécharger en meilleure qualité"
    vhf_pow = float(np.mean(spec[(freqs >= 12000.0) & (freqs < 16000.0)]) + 1e-12)
    vhf_db = 10.0 * math.log10(vhf_pow / mid_pow)
    if vhf_db < -48.0:
        return f"Source compressée (aigus coupés <12 kHz, {vhf_db:.0f} dB) — meilleure qualité recommandée"
    return None


def measure_lufs(audio: np.ndarray, sr: int, probe_wav: Path, target_lufs: float = -14.0) -> float | None:
    """Read-only EBU R128 integrated loudness probe (returns LUFS or None if silent)."""
    sf.write(str(probe_wav), audio.astype(np.float32), sr, subtype="FLOAT")
    probe_cmd = [
        "ffmpeg", "-y", "-hide_banner", "-i", str(probe_wav),
        "-af", f"loudnorm=I={target_lufs}:TP=-1.5:LRA=9:print_format=json",
        "-f", "null", "-",
    ]
    probe = subprocess.run(probe_cmd, capture_output=True, text=True)
    m = re.search(r"\{[^{}]*\"input_i\"[^{}]*\}", probe.stderr, re.S)
    if m:
        try:
            in_i = float(json.loads(m.group(0))["input_i"])
            if math.isfinite(in_i) and in_i > -70.0:
                return in_i
        except (ValueError, KeyError):
            pass
    return None


def export_car_m4a(
    audio: np.ndarray,
    sr: int,
    dst_m4a: Path,
    tmp_dir: Path,
    target_lufs: float = -14.0,
    max_makeup_db: float = 5.0,
    ref_gain_db: float | None = None,
    seam_welded: bool = False,
) -> None:
    """Studio car mastering: 25 Hz subsonic clean -> track-anchored EBU R128 gain ->
    zero-distortion lookahead limiting -> stripped 256 kbps AAC encode.

    Anchors every step to the full track's reference gain (`ref_gain_db`) and allows up to
    `max_makeup_db` smooth makeup on sparse early stems, with lookahead transient control
    capped at ~4.5 dB max GR so early steps stay clearly audible in a moving car without
    clipping, pumping, or distorting transients.
    """
    cleaned = subsonic_clean(audio, sr, cutoff_hz=25.0)
    raw_wav = tmp_dir / f"{dst_m4a.stem}_raw.wav"
    in_i = measure_lufs(cleaned, sr, raw_wav, target_lufs=target_lufs)

    if ref_gain_db is not None:
        gain_db = ref_gain_db
        if in_i is not None and max_makeup_db > 0.0:
            deficit_db = max(0.0, target_lufs - (in_i + ref_gain_db))
            gain_db += min(max_makeup_db, deficit_db * 0.55)
    elif in_i is not None:
        gain_db = min(6.0, max(-12.0, target_lufs - in_i))
    else:
        gain_db = 0.0

    # Cap pre-limiter peak to <= 1.25 (max ~4.3 dB transparent lookahead GR) and p99.95 <= 0.88
    lin_gain = float(10.0 ** (gain_db / 20.0))
    abs_audio = np.abs(cleaned)
    peak_abs = float(np.max(abs_audio)) if abs_audio.size else 0.0
    if peak_abs > 1e-6:
        peak_p9995 = float(np.percentile(abs_audio, 99.95))
        cap_abs = 1.25 / peak_abs
        cap_p99 = (0.88 / peak_p9995) if peak_p9995 > 1e-6 else cap_abs
        lin_gain = min(lin_gain, cap_abs, cap_p99)

    gained = cleaned * lin_gain
    limited = transparent_limit(gained, sr, threshold=0.76, ceiling=0.85)
    # Never fade to zero when seam_welded=True: sample -1 already connects seamlessly to sample 0!
    final = limited if seam_welded else apply_fades(limited, sr)

    tmp_wav = tmp_dir / f"{dst_m4a.stem}.wav"
    sf.write(str(tmp_wav), final, sr, subtype="FLOAT")

    dst_m4a.parent.mkdir(parents=True, exist_ok=True)
    run_ffmpeg([
        "-i", str(tmp_wav),
        "-map_metadata", "-1",
        "-fflags", "+bitexact",
        "-c:a", "aac",
        "-b:a", AAC_BITRATE,
        "-movflags", "+faststart",
        str(dst_m4a),
    ])


def make_ai_separator(
    model_name: str,
    model_dir: Path,
    vocal_model_names: tuple[str, ...] | None = DEFAULT_VOCAL_MODELS,
) -> tuple[
    Callable[[Any, Path], dict[str, np.ndarray]] | None,
    Callable[[Any, Path], dict[str, np.ndarray]],
]:
    """Load 2-stage studio GPU models once in VRAM and return (vocal_sep_fn, inst_sep_fn).

    Stage 1 runs a dual-architecture spectral ensemble (Mel-Band RoFormer Becruily +
    BS-RoFormer Resurrection combined via complex max-magnitude STFT) in native FP16
    Tensor Cores (keeping RoPE rotary angles & STFT/iSTFT accumulation in full FP32 ->
    1.7x faster with <-55 dB delta vs FP32). Stage 2 runs 6-stem BS-RoFormer-SW.
    """
    import logging
    import torch
    from audio_separator.separator import Separator

    if torch.cuda.is_available():
        torch.backends.cuda.matmul.allow_tf32 = True
        torch.backends.cudnn.allow_tf32 = True
        torch.backends.cudnn.benchmark = True

    model_dir.mkdir(parents=True, exist_ok=True)
    scratch_dir = model_dir / "_scratch"
    scratch_dir.mkdir(parents=True, exist_ok=True)

    mdxc_hq = {
        "segment_size": 256,
        "override_model_segment_size": False,
        "batch_size": 2,
        "overlap": 4,
        "pitch_shift": 0,
    }

    def _load(m_name: str) -> Any:
        s = Separator(
            log_level=logging.WARNING,
            model_file_dir=str(model_dir),
            output_dir=str(scratch_dir),
            output_format="WAV",
            normalization_threshold=0.98,
            use_soundfile=True,
            use_autocast=False,
            use_native_fp16=torch.cuda.is_available(),
            mdxc_params=mdxc_hq,
        )
        s.load_model(model_filename=m_name)
        return s

    vocal_seps = [_load(m) for m in (vocal_model_names or ())]
    inst_sep = _load(model_name)

    def _to_arr(src: Any) -> np.ndarray:
        if isinstance(src, np.ndarray):
            return np.asarray(src, dtype=np.float32)
        arr, _ = sf.read(str(src), dtype="float32", always_2d=True)
        return arr

    def _run_one(sep_obj: Any, arr: np.ndarray) -> dict[str, np.ndarray]:
        raw_out = sep_obj.model_instance.separate(arr.copy(), return_numpy=True)
        stems: dict[str, np.ndarray] = {}
        for k, v in raw_out.items():
            kl = k.lower()
            name = kl if kl in ("vocals", "instrumental", "drums", "bass", "guitar", "piano", "other") else map_stem_name(f"({kl})")
            if name:
                stems[name] = np.asarray(v, dtype=np.float32)
        if "instrumental" not in stems and "other" in stems and "vocals" in stems and len(stems) == 2:
            stems["instrumental"] = stems["other"]
        if "instrumental" in stems and "vocals" not in stems:
            stems["vocals"] = (arr - stems["instrumental"]).astype(np.float32)
        elif "vocals" in stems and "instrumental" not in stems and len(stems) == 1:
            stems["instrumental"] = (arr - stems["vocals"]).astype(np.float32)
        return stems

    def _run_vocal_stage(src: Any, _wd: Path) -> dict[str, np.ndarray]:
        arr = _to_arr(src)
        if len(vocal_seps) == 1:
            return _run_one(vocal_seps[0], arr)
        inst_preds = [_run_one(s, arr)["instrumental"] for s in vocal_seps]
        ens_inst = inst_preds[0]
        for nxt in inst_preds[1:]:
            ens_inst = ensemble_max_spec(ens_inst, nxt)
        ens_voc = (arr[: len(ens_inst)] - ens_inst).astype(np.float32)
        return {"instrumental": ens_inst, "vocals": ens_voc}

    def _run_inst_stage(src: Any, _wd: Path) -> dict[str, np.ndarray]:
        arr = _to_arr(src)
        return _run_one(inst_sep, arr)

    def _probe_vocal_stage(src: Any, _wd: Path) -> dict[str, np.ndarray]:
        """Fast single-model vocal presence check (reuses already-loaded model 0, ~0.8s per clip)."""
        return _run_one(vocal_seps[0], _to_arr(src))

    setattr(_run_vocal_stage, "_accepts_numpy", True)
    setattr(_run_vocal_stage, "_probe_fn", _probe_vocal_stage if vocal_seps else None)
    setattr(_probe_vocal_stage, "_accepts_numpy", True)
    setattr(_run_inst_stage, "_accepts_numpy", True)
    vocal_fn = _run_vocal_stage if vocal_seps else None
    return vocal_fn, _run_inst_stage


def _loop_has_clear_vocals(voc_loop: np.ndarray, orig_loop: np.ndarray, sr: int) -> tuple[bool, dict[str, float]]:
    full_rms = float(np.sqrt(np.mean(orig_loop**2)) + 1e-9)
    st = analyze_stem(voc_loop, full_rms, sr)
    ok = st["rel_db"] >= MIN_LOOP_VOCAL_DB and st["active_frac"] >= MIN_LOOP_VOCAL_ACTIVE
    return ok, st


def _find_sung_segment_from_vocals(
    voc_scan: np.ndarray,
    mix_scan: np.ndarray,
    scan_start_sec: float,
    sr: int,
    target_sec: float,
) -> tuple[float, float, dict[str, float]] | None:
    """Locate the strongest sung window inside a pre-separated full-song vocal scan (250 ms blocks)."""
    blk = max(1, int(round(sr * 0.25)))
    n_blks = min(len(voc_scan), len(mix_scan)) // blk
    win_blks = max(16, int(round(target_sec / 0.25)))
    if n_blks < win_blks:
        return None

    v_p = np.mean(voc_scan[: n_blks * blk].reshape(n_blks, blk, -1) ** 2, axis=(1, 2))
    m_p = np.mean(mix_scan[: n_blks * blk].reshape(n_blks, blk, -1) ** 2, axis=(1, 2))
    v_rms_b = np.sqrt(v_p + 1e-12)

    cs_v = np.concatenate([[0.0], np.cumsum(v_p)])
    cs_m = np.concatenate([[0.0], np.cumsum(m_p)])
    n_win = n_blks - win_blks + 1
    win_v_rms = np.sqrt((cs_v[win_blks:] - cs_v[:-win_blks]) / win_blks + 1e-12)
    win_m_rms = np.sqrt((cs_m[win_blks:] - cs_m[:-win_blks]) / win_blks + 1e-12)
    win_rel_db = 20.0 * np.log10(win_v_rms / np.maximum(win_m_rms, 1e-9))

    best_clear: tuple[float, int, float, float] | None = None
    best_any: tuple[float, int, float, float] | None = None
    m_p95 = float(np.percentile(win_m_rms, 95)) + 1e-9
    for i in range(0, n_win, 2):  # 0.5s stride
        m_rms = float(win_m_rms[i])
        rel_db = float(win_rel_db[i])
        floor = max(m_rms * (10.0 ** (-32.0 / 20.0)), 10.0 ** (-48.0 / 20.0))
        act = float(np.mean(v_rms_b[i : i + win_blks] >= floor))
        loud_n = min(1.0, m_rms / m_p95)
        db_n = max(0.0, min(1.0, (rel_db + 20.0) / 16.0))
        score = 0.40 * loud_n + 0.35 * act + 0.25 * db_n
        if rel_db >= MIN_LOOP_VOCAL_DB and act >= MIN_LOOP_VOCAL_ACTIVE:
            if best_clear is None or score > best_clear[0]:
                best_clear = (score, i, rel_db, act)
        elif rel_db >= STEM_THRESHOLDS["vocals"]["rel_db"] and act >= STEM_THRESHOLDS["vocals"]["active_frac"]:
            if best_any is None or score > best_any[0]:
                best_any = (score, i, rel_db, act)

    pick = best_clear or best_any
    if pick is None:
        return None
    _, best_i, best_db, best_act = pick
    s_sec = scan_start_sec + best_i * 0.25
    e_sec = s_sec + win_blks * 0.25
    return s_sec, e_sec, {"rel_db": round(best_db, 2), "active_frac": round(best_act, 3)}


def _fit_stereo(arr: np.ndarray, target_len: int) -> np.ndarray:
    if arr.ndim == 1:
        arr = np.stack([arr, arr], axis=1)
    elif arr.shape[1] == 1:
        arr = np.repeat(arr, 2, axis=1)
    if len(arr) < target_len:
        return np.pad(arr, ((0, target_len - len(arr)), (0, 0)))
    return arr[:target_len]


def _prepare_track_cpu(
    src_path: Path,
    out_data_dir: Path,
    model_name: str,
    clip_sec: float = 14.0,
    override: dict[str, Any] | None = None,
    force: bool = False,
    year_cache_path: Path | None = None,
    enable_year_lookup: bool = True,
) -> tuple[str, Any]:
    """Stage A (CPU-only, thread-safe): cache check, metadata/iTunes lookup, decode & chorus detection."""
    override = override or {}
    if override.get("exclude"):
        return ("excluded", None)

    track_id = file_fingerprint(src_path)
    track_dir = out_data_dir / "tracks" / track_id
    meta_path = track_dir / "meta.json"

    cache_payload = json.dumps(
        {"v": PIPELINE_VERSION, "id": track_id, "model": model_name, "clip_sec": clip_sec, "override": override},
        sort_keys=True,
    )
    cache_key = hashlib.sha256(cache_payload.encode()).hexdigest()[:16]

    if not force and meta_path.exists():
        try:
            existing = json.loads(meta_path.read_text(encoding="utf-8"))
            if existing.get("cache_key") == cache_key:
                entry = existing["entry"]
                needed = [s["file"] for s in entry["steps"]] + [entry["reveal"]]
                # Recompute legacy cached tracks whose loop lacked clear vocals until vocal-checked
                voc_st = existing.get("stem_stats", {}).get("vocals", {})
                has_good_voc = (
                    voc_st.get("rel_db", -99.0) >= MIN_LOOP_VOCAL_DB
                    and voc_st.get("active_frac", 0.0) >= MIN_LOOP_VOCAL_ACTIVE
                )
                vocal_ok = (
                    bool(existing.get("vocal_checked"))
                    or has_good_voc
                    or ("start_sec" in override)
                    or ("order" in override)
                )
                dur_ok = (
                    bool(existing.get("long_loop_checked"))
                    or float(entry.get("duration", 0.0)) >= MIN_LOOP_SEC
                    or ("start_sec" in override)
                )
                step_names = {s["instrument"] for s in entry.get("steps", [])}
                dr_st = existing.get("stem_stats", {}).get("drums", {})
                ba_st = existing.get("stem_stats", {}).get("bass", {})
                missed_rhythm = (
                    ("drums" not in step_names and dr_st.get("rel_db", -99.0) >= -22.5 and dr_st.get("active_frac", 0.0) >= 0.45)
                    or ("bass" not in step_names and ba_st.get("rel_db", -99.0) >= -19.5 and ba_st.get("active_frac", 0.0) >= 0.75)
                )
                rhythm_ok = bool(existing.get("inst_rel_checked")) or (not missed_rhythm) or ("order" in override)
                loop_v2_ok = bool(existing.get("loop_v3_checked")) or ("start_sec" in override)
                if vocal_ok and dur_ok and rhythm_ok and loop_v2_ok and all((out_data_dir / rel).exists() for rel in needed):
                    changed = False
                    if entry.get("artist") == "Inconnu":
                        fresh_meta = extract_metadata(src_path)
                        if fresh_meta["artist"] != "Inconnu":
                            entry["artist"] = fresh_meta["artist"]
                            entry["title"] = fresh_meta["title"]
                            changed = True
                    if enable_year_lookup and "year" not in override:
                        enr = lookup_itunes_metadata(entry["artist"], entry["title"], year_cache_path)
                        if entry.get("artist") == "Inconnu" and enr.get("artist"):
                            entry["artist"] = enr["artist"]
                            if enr.get("title"):
                                entry["title"] = enr["title"]
                            changed = True
                        if enr.get("year") is not None:
                            best_yr = min(entry["year"], enr["year"]) if entry.get("year") else enr["year"]
                            if best_yr != entry.get("year"):
                                entry["year"] = best_yr
                                entry["decade"] = f"{(best_yr // 10) * 10}s"
                                changed = True
                    if changed:
                        meta_path.write_text(json.dumps(existing, ensure_ascii=False, indent=2), encoding="utf-8")
                    return ("cached", entry)
        except Exception:
            pass

    meta = extract_metadata(src_path)
    for k in ("artist", "title", "year"):
        if k in override and override[k] is not None:
            meta[k] = override[k]
    if enable_year_lookup and "year" not in override:
        enr = lookup_itunes_metadata(meta["artist"], meta["title"], year_cache_path)
        if meta.get("artist") == "Inconnu" and enr.get("artist"):
            meta["artist"] = enr["artist"]
            if enr.get("title"):
                meta["title"] = enr["title"]
        if enr.get("year") is not None:
            # Take earliest year so 2022 Remaster ID3 tags don't mask a 1980 original release
            meta["year"] = min(meta["year"], enr["year"]) if meta.get("year") else enr["year"]
    meta["decade"] = f"{(int(meta['year']) // 10) * 10}s" if meta.get("year") else None

    with tempfile.TemporaryDirectory(prefix="bandle_pre_") as td:
        full_wav = Path(td) / "source.wav"
        stereo, sr = decode_to_wav(src_path, full_wav, sr=SAMPLE_RATE)

    quality_warning = assess_source_quality(stereo, sr)
    total_sec = len(stereo) / sr

    manual_window = "start_sec" in override
    alt_candidates: list[tuple[float, float, int]] = []
    downbeat_times = np.zeros(0, dtype=np.float32)
    if manual_window:
        start_sec = max(0.0, min(float(override["start_sec"]), max(0.0, total_sec - 5.0)))
        dur_ov = float(override.get("duration_sec", clip_sec))
        end_sec = min(total_sec, start_sec + dur_ov)
        bpm = 0
    else:
        cands, downbeat_times = detect_candidate_segments(stereo, sr, target_sec=clip_sec, max_candidates=6)
        start_sec, end_sec, bpm = cands[0]
        alt_candidates = cands[1:]

    pre_pad = PAD_SEC if manual_window else (PAD_SEC + PICKUP_SEARCH_SEC + 0.25)
    wide_start = max(0.0, start_sec - pre_pad)
    wide_end = min(total_sec, end_sec + PAD_SEC)
    wide_clip = stereo[int(round(wide_start * sr)) : int(round(wide_end * sr))].copy()

    pad_start = max(0.0, start_sec - PAD_SEC)
    pad_end = min(total_sec, end_sec + PAD_SEC)
    padded_fallback = stereo[int(round(pad_start * sr)) : int(round(pad_end * sr))].copy()

    return (
        "ready",
        {
            "track_id": track_id,
            "track_dir": track_dir,
            "meta_path": meta_path,
            "cache_key": cache_key,
            "meta": meta,
            "override": override,
            "quality_warning": quality_warning,
            "sr": sr,
            "clip_sec": clip_sec,
            "bpm": bpm,
            "start_sec": start_sec,
            "end_sec": end_sec,
            "manual_window": manual_window,
            "alt_candidates": alt_candidates,
            "downbeat_times": downbeat_times,
            "stereo": stereo,
            "wide_start": wide_start,
            "wide_end": wide_end,
            "wide_clip": wide_clip,
            "pad_start_fallback": pad_start,
            "padded_fallback": padded_fallback,
        },
    )


def _separate_track_gpu(
    prep: dict[str, Any],
    vocal_separate_fn: Callable[[Any, Path], dict[str, np.ndarray]] | None,
    separate_fn: Callable[[Any, Path], dict[str, np.ndarray]],
) -> dict[str, Any]:
    """Stage B (GPU thread): 2-stage AI separation, vocal-guaranteed loop rescue & pickup breath alignment."""
    sr = prep["sr"]
    stereo = prep["stereo"]
    total_sec = len(stereo) / sr
    clip_sec = prep["clip_sec"]
    start_sec = prep["start_sec"]
    end_sec = prep["end_sec"]
    bpm = prep["bpm"]
    manual_window = prep["manual_window"]
    alt_candidates = prep["alt_candidates"]
    downbeat_times = prep["downbeat_times"]
    wide_start = prep["wide_start"]
    wide_end = prep["wide_end"]
    wide_clip = prep["wide_clip"]
    clean_inst_padded: np.ndarray | None = None
    vocal_switched = False
    seam_err_ms = 0.0

    with tempfile.TemporaryDirectory(prefix="bandle_gpu_") as td:
        tmp_dir = Path(td)
        stems_dir = tmp_dir / "stems"
        stems_dir.mkdir()

        def _invoke(fn: Callable[[Any, Path], dict[str, np.ndarray]], arr: np.ndarray, fname: str) -> dict[str, np.ndarray]:
            if getattr(fn, "_accepts_numpy", False):
                return fn(arr, stems_dir)
            wav_p = tmp_dir / fname
            sf.write(str(wav_p), arr, sr, subtype="FLOAT")
            return fn(wav_p, stems_dir)

        def _find_vocal_replacement(orig_st: dict[str, float]) -> tuple[float, float, int] | None:
            """Fast-probe alternate musical candidates, then full-song vocal scan if needed."""
            probe_fn = getattr(vocal_separate_fn, "_probe_fn", None) or vocal_separate_fn or separate_fn
            best_fb: tuple[float, float, float, float, int] | None = None  # (act, rel_db, cs, ce, cb)
            orig_act = orig_st.get("active_frac", 0.0)

            for idx_c, (raw_s, raw_e, raw_b) in enumerate(alt_candidates):
                cs, ce, cb = _finalize_candidate(stereo, sr, raw_s, raw_e, raw_b, clip_sec)
                i0, i1 = int(round(cs * sr)), int(round(ce * sr))
                if i1 - i0 < sr * 4:
                    continue
                seg = stereo[i0:i1].copy()
                p_out = _invoke(probe_fn, seg, f"probe_{idx_c}.wav")
                if "vocals" not in p_out:
                    continue
                v_seg = _fit_stereo(p_out["vocals"], len(seg))
                ok, st = _loop_has_clear_vocals(v_seg, seg, sr)
                if ok:
                    return cs, ce, cb
                if (
                    st["rel_db"] >= STEM_THRESHOLDS["vocals"]["rel_db"]
                    and st["active_frac"] >= STEM_THRESHOLDS["vocals"]["active_frac"]
                    and (best_fb is None or (st["active_frac"], st["rel_db"]) > (best_fb[0], best_fb[1]))
                ):
                    best_fb = (st["active_frac"], st["rel_db"], cs, ce, cb)

            # All top chorus candidates lacked clear vocals -> run single-model scan across middle 84% of song
            if total_sec > clip_sec + 6.0:
                scan_s = max(0.0, total_sec * 0.08)
                scan_e = min(total_sec, total_sec * 0.92)
                s0_i, s1_i = int(round(scan_s * sr)), int(round(scan_e * sr))
                scan_target = min(max(clip_sec, TARGET_LOOP_SEC), max(clip_sec, (scan_e - scan_s) * 0.75))
                if s1_i - s0_i > int(scan_target * sr):
                    scan_arr = stereo[s0_i:s1_i].copy()
                    s_out = _invoke(probe_fn, scan_arr, "vocal_scan.wav")
                    if "vocals" in s_out:
                        voc_scan = _fit_stereo(s_out["vocals"], len(scan_arr))
                        found = _find_sung_segment_from_vocals(voc_scan, scan_arr, scan_s, sr, scan_target)
                        if found is not None:
                            rs, re_t, _ = found
                            if len(downbeat_times) > 0:
                                diffs = np.abs(downbeat_times - rs)
                                j = int(np.argmin(diffs))
                                if float(diffs[j]) <= 2.5:
                                    shift_db = float(downbeat_times[j]) - rs
                                    rs = max(0.0, float(downbeat_times[j]))
                                    re_t = min(total_sec, re_t + shift_db)
                            cs, ce, cb = _finalize_candidate(stereo, sr, rs, re_t, bpm, clip_sec)
                            lo = max(0, int(round((cs - scan_s) * sr)))
                            hi = min(len(voc_scan), int(round((ce - scan_s) * sr)))
                            if hi - lo >= sr * 4:
                                ok, st = _loop_has_clear_vocals(voc_scan[lo:hi], scan_arr[lo:hi], sr)
                                if ok:
                                    return cs, ce, cb
                                if (
                                    st["rel_db"] >= STEM_THRESHOLDS["vocals"]["rel_db"]
                                    and st["active_frac"] >= STEM_THRESHOLDS["vocals"]["active_frac"]
                                    and (best_fb is None or (st["active_frac"], st["rel_db"]) > (best_fb[0], best_fb[1]))
                                ):
                                    best_fb = (st["active_frac"], st["rel_db"], cs, ce, cb)
                            # If local autocorrelation shortened the loop off the sung phrase, keep full sung window
                            rs_b, re_b = refine_loop_boundaries(stereo, sr, rs, min(total_sec, re_t))
                            lo2 = max(0, int(round((rs_b - scan_s) * sr)))
                            hi2 = min(len(voc_scan), int(round((re_b - scan_s) * sr)))
                            if hi2 - lo2 >= sr * 4:
                                ok2, st2 = _loop_has_clear_vocals(voc_scan[lo2:hi2], scan_arr[lo2:hi2], sr)
                                if ok2:
                                    return round(rs_b, 4), round(re_b, 4), bpm
                                if (
                                    st2["rel_db"] >= STEM_THRESHOLDS["vocals"]["rel_db"]
                                    and st2["active_frac"] >= STEM_THRESHOLDS["vocals"]["active_frac"]
                                    and (best_fb is None or (st2["active_frac"], st2["rel_db"]) > (best_fb[0], best_fb[1]))
                                ):
                                    best_fb = (st2["active_frac"], st2["rel_db"], round(rs_b, 4), round(re_b, 4), bpm)

            if best_fb is not None and best_fb[0] >= orig_act + 0.12:
                return best_fb[2], best_fb[3], best_fb[4]
            return None

        if vocal_separate_fn is not None:
            v_out = _invoke(vocal_separate_fn, wide_clip, "wide.wav")
            if "vocals" in v_out and "instrumental" in v_out:
                voc_wide = _fit_stereo(v_out["vocals"], len(wide_clip))
                inst_wide = _fit_stereo(v_out["instrumental"], len(wide_clip))

                # Verify that the chosen chorus actually contains real singing; retry if instrumental break!
                if not manual_window and total_sec > clip_sec + 3.0:
                    l0 = max(0, int(round((start_sec - wide_start) * sr)))
                    l1 = min(len(wide_clip), int(round((end_sec - wide_start) * sr)))
                    voc_ok, voc_st = _loop_has_clear_vocals(voc_wide[l0:l1], wide_clip[l0:l1], sr)
                    if not voc_ok:
                        repl = _find_vocal_replacement(voc_st)
                        if repl is not None:
                            start_sec, end_sec, new_bpm = repl
                            if new_bpm > 0:
                                bpm = new_bpm
                            pre_pad = PAD_SEC + PICKUP_SEARCH_SEC + 0.25
                            wide_start = max(0.0, start_sec - pre_pad)
                            wide_end = min(total_sec, end_sec + PAD_SEC)
                            wide_clip = stereo[int(round(wide_start * sr)) : int(round(wide_end * sr))].copy()
                            v_out2 = _invoke(vocal_separate_fn, wide_clip, "wide_voc.wav")
                            if "vocals" in v_out2 and "instrumental" in v_out2:
                                voc_wide = _fit_stereo(v_out2["vocals"], len(wide_clip))
                                inst_wide = _fit_stereo(v_out2["instrumental"], len(wide_clip))
                                vocal_switched = True

                if not manual_window:
                    # Micro beat-lock + closed-loop seam retro-check on PURE VOCAL-FREE inst_wide!
                    start_sec, end_sec, seam_err_ms = refine_loop_on_clean_inst(inst_wide, sr, wide_start, start_sec, end_sec, bpm)
                    loop_dur = end_sec - start_sec
                    shift = align_loop_to_vocal_phrases(voc_wide, sr, start_sec - wide_start, loop_dur)
                    if shift < -0.01:
                        cand_s = max(wide_start + 0.5, start_sec + shift)
                        start_sec = round(cand_s, 4)
                        end_sec = round(cand_s + loop_dur, 4)

                pad_start = max(wide_start, start_sec - PAD_SEC)
                pad_end = min(wide_end, end_sec + PAD_SEC)
                rel_p0 = int(round((pad_start - wide_start) * sr))
                rel_p1 = min(len(wide_clip), int(round((pad_end - wide_start) * sr)))
                padded_clip = wide_clip[rel_p0:rel_p1]
                clean_inst_padded = inst_wide[rel_p0:rel_p1]
                stage1_vocals_padded = voc_wide[rel_p0:rel_p1]

                raw_stems = _invoke(separate_fn, clean_inst_padded, "clean_inst.wav")
                raw_stems["vocals"] = stage1_vocals_padded
            else:
                pad_start = prep["pad_start_fallback"]
                padded_clip = prep["padded_fallback"]
                raw_stems = _invoke(separate_fn, padded_clip, "padded.wav")
        else:
            pad_start = prep["pad_start_fallback"]
            padded_clip = prep["padded_fallback"]
            raw_stems = _invoke(separate_fn, padded_clip, "padded.wav")
            if not manual_window and total_sec > clip_sec + 3.0 and "vocals" in raw_stems:
                l0 = max(0, int(round((start_sec - pad_start) * sr)))
                l1 = min(len(padded_clip), int(round((end_sec - pad_start) * sr)))
                v_fit = _fit_stereo(raw_stems["vocals"], len(padded_clip))
                voc_ok, voc_st = _loop_has_clear_vocals(v_fit[l0:l1], padded_clip[l0:l1], sr)
                if not voc_ok:
                    repl = _find_vocal_replacement(voc_st)
                    if repl is not None:
                        start_sec, end_sec, new_bpm = repl
                        if new_bpm > 0:
                            bpm = new_bpm
                        pad_start = max(0.0, start_sec - PAD_SEC)
                        pad_end = min(total_sec, end_sec + PAD_SEC)
                        padded_clip = stereo[int(round(pad_start * sr)) : int(round(pad_end * sr))].copy()
                        raw_stems = _invoke(separate_fn, padded_clip, "padded_voc.wav")
                        vocal_switched = True

    # Release large audio buffers from prep now that GPU stage is done
    prep["bpm"] = bpm
    prep["stereo"] = None
    prep["wide_clip"] = None
    prep["padded_fallback"] = None

    return {
        "start_sec": start_sec,
        "end_sec": end_sec,
        "pad_start": pad_start,
        "padded_clip": padded_clip,
        "clean_inst_padded": clean_inst_padded,
        "raw_stems": raw_stems,
        "vocal_switched": vocal_switched,
        "seam_err_ms": seam_err_ms,
    }


def _export_track_cpu(
    prep: dict[str, Any],
    gpu_out: dict[str, Any],
    out_data_dir: Path,
) -> dict[str, Any]:
    """Stage C (CPU-only, thread-safe): stem selection, seamless loop weld, studio mastering & AAC encode."""
    sr = prep["sr"]
    track_id = prep["track_id"]
    track_dir = prep["track_dir"]
    meta_path = prep["meta_path"]
    cache_key = prep["cache_key"]
    meta = prep["meta"]
    override = prep["override"]

    start_sec = gpu_out["start_sec"]
    end_sec = gpu_out["end_sec"]
    pad_start = gpu_out["pad_start"]
    padded_clip = gpu_out["padded_clip"]
    clean_inst_padded = gpu_out["clean_inst_padded"]
    raw_stems = gpu_out["raw_stems"]

    trim_left = int(round((start_sec - pad_start) * sr))
    clip_len = max(1, int(round((end_sec - start_sec) * sr)))
    trim_right = min(len(padded_clip), trim_left + clip_len)
    exact_len = trim_right - trim_left
    orig_clip = padded_clip[trim_left:trim_right]

    padded_len = len(padded_clip)
    clean_inst_trimmed = (
        clean_inst_padded[trim_left : trim_left + exact_len]
        if clean_inst_padded is not None
        else None
    )

    padded_stems: dict[str, np.ndarray] = {}
    trimmed_stems: dict[str, np.ndarray] = {}
    for name, arr in raw_stems.items():
        fitted = _fit_stereo(arr, padded_len)
        padded_stems[name] = fitted
        trimmed_stems[name] = fitted[trim_left : trim_left + exact_len]

    ordered, stem_stats = select_and_order_stems(
        trimmed_stems,
        orig_clip,
        sr,
        custom_order=override.get("order"),
        clean_inst=clean_inst_trimmed,
    )

    if "keys_guitar" in ordered and "guitar" in padded_stems and "piano" in padded_stems:
        padded_stems["keys_guitar"] = (
            padded_stems["guitar"].astype(np.float64) + padded_stems["piano"].astype(np.float64)
        ).astype(np.float32)

    # In 2-stage mode, redefine `other` as exact residual (clean_inst - sum(kept dedicated insts))
    if clean_inst_padded is not None and not override.get("order"):
        kept_dedicated = [s for s in ordered if s not in ("other", "vocals")]
        if "other" in ordered:
            rem_padded = clean_inst_padded.astype(np.float64)
            for s in kept_dedicated:
                rem_padded -= padded_stems[s].astype(np.float64)
            padded_stems["other"] = rem_padded.astype(np.float32)

    if track_dir.exists():
        shutil.rmtree(track_dir)
    track_dir.mkdir(parents=True, exist_ok=True)

    orig_loop, orig_welded = make_seamless_loop(padded_clip, trim_left, exact_len, sr)
    inst_loop, inst_welded = (
        make_seamless_loop(clean_inst_padded, trim_left, exact_len, sr)
        if clean_inst_padded is not None
        else (None, False)
    )

    orig_export, loop_margin = wrap_loop_margins(orig_loop, sr) if orig_welded else (orig_loop, 0.0)
    inst_export = wrap_loop_margins(inst_loop, sr)[0] if (inst_loop is not None and inst_welded) else inst_loop

    with tempfile.TemporaryDirectory(prefix="bandle_exp_") as td:
        tmp_dir = Path(td)
        ref_lufs = measure_lufs(orig_export, sr, tmp_dir / "ref_probe.wav", target_lufs=-14.0)
        ref_gain_db = min(10.0, max(-12.0, -14.0 - ref_lufs)) if ref_lufs is not None else 0.0

        last_inst_idx = max(
            (i for i, name in enumerate(ordered) if name != "vocals"),
            default=-1,
        )

        steps_meta: list[dict[str, str]] = []
        acc_padded = np.zeros_like(padded_clip, dtype=np.float64)
        final_full_file: Path | None = None
        for idx, stem_name in enumerate(ordered, start=1):
            acc_padded += padded_stems[stem_name].astype(np.float64)
            rel_file = f"tracks/{track_id}/step_{idx}.m4a"
            is_full_final = (
                not override.get("order")
                and idx == len(ordered)
                and "vocals" in ordered
            )
            is_full_inst = (
                not override.get("order")
                and inst_export is not None
                and "other" in ordered
                and (idx - 1) == last_inst_idx
            )
            if is_full_final:
                step_audio, welded = orig_export, orig_welded
            elif is_full_inst:
                step_audio, welded = inst_export, inst_welded
            else:
                raw_step_loop, welded = make_seamless_loop(acc_padded, trim_left, exact_len, sr)
                step_audio = wrap_loop_margins(raw_step_loop, sr)[0] if welded else raw_step_loop
            dst_path = out_data_dir / rel_file
            export_car_m4a(
                step_audio,
                sr,
                dst_path,
                tmp_dir,
                max_makeup_db=0.0 if is_full_final else 5.0,
                ref_gain_db=ref_gain_db,
                seam_welded=welded,
            )
            if is_full_final:
                final_full_file = dst_path
            steps_meta.append({
                "instrument": stem_name,
                "label": STEM_LABELS.get(stem_name, stem_name),
                "file": rel_file,
            })

        reveal_rel = f"tracks/{track_id}/reveal.m4a"
        reveal_path = out_data_dir / reveal_rel
        if final_full_file is not None and final_full_file.exists():
            # Bit-identical to orig_export step -> copy directly, saves 1 full FFmpeg probe+encode
            shutil.copy2(final_full_file, reveal_path)
        else:
            export_car_m4a(
                orig_export,
                sr,
                reveal_path,
                tmp_dir,
                max_makeup_db=0.0,
                ref_gain_db=ref_gain_db,
                seam_welded=orig_welded,
            )

    content_rev = hashlib.sha256(
        f"{cache_key}:{round(start_sec, 3)}:{round(exact_len / sr, 3)}:{','.join(ordered)}".encode()
    ).hexdigest()[:16]
    entry = {
        "id": track_id,
        "rev": content_rev,
        "artist": meta["artist"],
        "title": meta["title"],
        "year": meta["year"],
        "decade": meta["decade"],
        "bpm": prep["bpm"],
        "duration": round(exact_len / sr, 6),
        "loop_start": loop_margin,
        "file_duration": round(len(orig_export) / sr, 6),
        "start_sec": round(start_sec, 4),
        "steps": steps_meta,
        "reveal": reveal_rel,
        "quality_warning": prep["quality_warning"],
    }
    tmp_meta = meta_path.with_suffix(".json.tmp")
    tmp_meta.write_text(
        json.dumps(
            {
                "cache_key": cache_key,
                "vocal_checked": True,
                "long_loop_checked": True,
                "inst_rel_checked": True,
                "loop_v2_checked": True,
                "loop_v3_checked": True,
                "seam_err_ms": float(gpu_out.get("seam_err_ms", 0.0)),
                "vocal_switched": bool(gpu_out.get("vocal_switched")),
                "entry": entry,
                "stem_stats": stem_stats,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    os.replace(tmp_meta, meta_path)
    return entry


def process_track(
    src_path: Path,
    out_data_dir: Path,
    separate_fn: Callable[[Any, Path], dict[str, np.ndarray]],
    model_name: str,
    clip_sec: float = 14.0,
    override: dict[str, Any] | None = None,
    force: bool = False,
    year_cache_path: Path | None = None,
    enable_year_lookup: bool = True,
    vocal_separate_fn: Callable[[Any, Path], dict[str, np.ndarray]] | None = None,
) -> dict[str, Any] | None:
    """Process a single source track into cumulative m4a steps and return its catalog entry."""
    status, payload = _prepare_track_cpu(
        src_path=src_path,
        out_data_dir=out_data_dir,
        model_name=model_name,
        clip_sec=clip_sec,
        override=override,
        force=force,
        year_cache_path=year_cache_path,
        enable_year_lookup=enable_year_lookup,
    )
    if status == "excluded":
        return None
    if status == "cached":
        return payload
    gpu_out = _separate_track_gpu(payload, vocal_separate_fn, separate_fn)
    return _export_track_cpu(payload, gpu_out, out_data_dir)


def write_catalog(out_data_dir: Path, entries: list[dict[str, Any]]) -> Path:
    dedup = {e["id"]: e for e in entries}
    ordered = sorted(dedup.values(), key=lambda t: (str(t.get("artist", "")).lower(), str(t.get("title", "")).lower()))
    catalog = {
        "version": PIPELINE_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "count": len(ordered),
        "tracks": ordered,
    }
    cat_path = out_data_dir / "catalog.json"
    cat_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_data_dir / "catalog.json.tmp"
    tmp_path.write_text(json.dumps(catalog, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp_path, cat_path)
    return cat_path


def find_audio_files(input_dir: Path, recursive: bool = True) -> list[Path]:
    it = input_dir.rglob("*") if recursive else input_dir.iterdir()
    return sorted(
        (p for p in it if p.is_file() and p.suffix.lower() in AUDIO_EXTENSIONS),
        key=lambda p: str(p).lower(),
    )


def _is_settled_for_processing(src: Path, settle_sec: float) -> bool:
    """Avoid reading half-written files while a parallel downloader writes into inputs/<artist>/."""
    if settle_sec <= 0:
        return True
    try:
        st = src.stat()
        if st.st_size < 16_384 or (time.time() - st.st_mtime) < settle_sec:
            return False
        for sibling in src.parent.iterdir():
            if not sibling.is_file():
                continue
            low = sibling.name.lower()
            if ".part" in low or sibling.suffix.lower() in {".ytdl", ".tmp", ".temp", ".webm"}:
                return False
            if (time.time() - sibling.stat().st_mtime) < settle_sec:
                return False
    except OSError:
        return False
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description="Bandle FR — Pipeline audio IA hors-ligne")
    parser.add_argument("input_dir", type=Path, help="Dossier contenant les morceaux sources")
    parser.add_argument("--out", type=Path, default=Path("web/data"), help="Dossier de sortie (catalog.json + tracks/)")
    parser.add_argument("--model", default=DEFAULT_MODEL, help=f"Modèle audio-separator (défaut: {DEFAULT_MODEL})")
    parser.add_argument("--models-dir", type=Path, default=Path(".models"), help="Cache local des modèles IA")
    parser.add_argument("--overrides", type=Path, default=Path("overrides.json"), help="Fichier JSON de recalages manuels")
    parser.add_argument("--clip-sec", type=float, default=14.0, help="Durée cible des extraits en secondes (défaut: 14)")
    parser.add_argument("--limit", type=int, default=0, help="Limiter au N premiers morceaux (0 = tous)")
    parser.add_argument("--top-level", action="store_true", help="Ne scanner que la racine de input_dir (ignorer les sous-dossiers)")
    parser.add_argument("--settle-sec", type=float, default=0.0, help="Ignorer les dossiers modifiés il y a moins de N secondes (téléchargement en cours)")
    parser.add_argument("--watch", action="store_true", help="Rescanner par ordre alphabétique jusqu'à fin des téléchargements")
    parser.add_argument("--force", action="store_true", help="Recalculer même si déjà en cache")
    parser.add_argument("--no-year-lookup", action="store_true", help="Désactiver la recherche en ligne de l'année de sortie")
    parser.add_argument("--show-titles", action="store_true", help="Afficher artiste/titre dans la console (sinon mode aveugle)")
    args = parser.parse_args()

    if not args.input_dir.exists():
        print(f"Erreur : dossier introuvable : {args.input_dir}", file=sys.stderr)
        return 1

    overrides: dict[str, Any] = {}
    if args.overrides.exists():
        overrides = json.loads(args.overrides.read_text(encoding="utf-8"))

    initial_files = find_audio_files(args.input_dir, recursive=not args.top_level)
    if not initial_files and not args.watch:
        print(f"Aucun fichier audio trouvé dans {args.input_dir}", file=sys.stderr)
        return 1

    print(f"Bandle FR pipeline v{PIPELINE_VERSION} — {len(initial_files)} morceau(x) détecté(s) | modèle: {args.model}", flush=True)
    if not args.show_titles:
        print("Mode aveugle actif (zéro spoil dans la console ; --show-titles pour afficher les noms).", flush=True)
    if args.watch or args.settle_sec > 0:
        print(f"Mode parallèle actif : ordre alphabétique A->Z, garde téléchargement={args.settle_sec:.0f}s, watch={args.watch}", flush=True)

    vocal_fn, inst_fn = make_ai_separator(args.model, args.models_dir)
    year_cache = args.models_dir / "year_cache.json"

    # Pre-seed with valid existing catalog entries so periodic atomic flushes grow monotonically
    entries_by_id: dict[str, dict[str, Any]] = {}
    existing_cat = args.out / "catalog.json"
    if existing_cat.exists() and not args.force:
        try:
            old = json.loads(existing_cat.read_text(encoding="utf-8"))
            if old.get("version") == PIPELINE_VERSION:
                for e in old.get("tracks", []):
                    needed = [s["file"] for s in e.get("steps", [])] + ([e["reveal"]] if e.get("reveal") else [])
                    if needed and all((args.out / rel).exists() for rel in needed):
                        entries_by_id[e["id"]] = e
        except Exception:
            pass

    errors = 0
    done_ids: set[str] = set()
    computed_total = 0
    last_ckpt_count = 0
    t_batch_start = time.perf_counter()
    idle_passes = 0
    pass_num = 0

    def _finish_export(fut: Future[dict[str, Any]], idx: int, total: int, label: str, t0_gpu: float, vocal_switched: bool = False) -> None:
        nonlocal errors, computed_total, last_ckpt_count
        try:
            entry = fut.result()
            entries_by_id[entry["id"]] = entry
            computed_total += 1
            dt = time.perf_counter() - t0_gpu
            chain = " -> ".join(s["instrument"] for s in entry["steps"])
            yr_tag = f" | {entry['year']}" if entry.get("year") else ""
            fix_tag = " [vocal-fix]" if vocal_switched else ("" if any(s["instrument"] == "vocals" for s in entry["steps"]) else " [instrumental]")
            warn_tag = f" | ⚠️ {entry['quality_warning']}" if entry.get("quality_warning") else ""
            print(
                f"[{idx:04d}/{total:04d}] {label} — {len(entry['steps'])} étapes ({chain}) | {entry['duration']}s @ {entry['start_sec']}s{yr_tag} ({dt:.1f}s){fix_tag}{warn_tag}",
                flush=True,
            )
            if computed_total - last_ckpt_count >= 25:
                write_catalog(args.out, list(entries_by_id.values()))
                last_ckpt_count = computed_total
                elapsed = time.perf_counter() - t_batch_start
                avg_s = elapsed / computed_total
                rem = max(0, total - len(done_ids))
                print(
                    f"  >>> Checkpoint catalog.json: {len(entries_by_id)} titres prêts | débit {avg_s:.1f}s/titre | reste ~{rem} (~{rem * avg_s / 60:.0f} min) | erreurs={errors}",
                    flush=True,
                )
        except Exception as exc:
            errors += 1
            print(f"[{idx:04d}/{total:04d}] {label} — ERREUR export: {exc}", file=sys.stderr, flush=True)

    # 3-stage CPU-prefetch -> GPU -> CPU-export pipeline: hides 100% of decode/chorus/AAC CPU time behind GPU!
    with ThreadPoolExecutor(max_workers=3) as pre_pool, ThreadPoolExecutor(max_workers=3) as post_pool:
        while True:
            pass_num += 1
            files = find_audio_files(args.input_dir, recursive=not args.top_level)
            if args.limit > 0:
                files = files[: args.limit]

            newly_handled = 0
            skipped_active = 0
            if pass_num > 1:
                print(f"\n--- Passe #{pass_num} ({len(files)} fichiers détectés, {len(entries_by_id)} prêts) ---", flush=True)

            # Build settled candidate list in strict alphabetical order
            queue_items: list[tuple[int, Path, str, str]] = []
            for idx, src in enumerate(files, start=1):
                if not _is_settled_for_processing(src, args.settle_sec):
                    skipped_active += 1
                    continue
                tid = file_fingerprint(src)
                if tid in done_ids and not args.force:
                    continue
                label = f"{src.stem}" if args.show_titles else tid
                queue_items.append((idx, src, tid, label))

            total_n = len(files)
            # Sliding prefetch window of 4 items ahead on pre_pool + bounded 4 in-flight exports on post_pool
            pre_window: list[tuple[int, str, str, Future[tuple[str, Any]]]] = []
            post_window: list[tuple[int, str, float, Future[dict[str, Any]], bool]] = []
            q_pos = 0

            def _refill_pre() -> None:
                nonlocal q_pos
                while q_pos < len(queue_items) and len(pre_window) < 4:
                    idx, src, tid, label = queue_items[q_pos]
                    q_pos += 1
                    fut = pre_pool.submit(
                        _prepare_track_cpu,
                        src,
                        args.out,
                        args.model,
                        args.clip_sec,
                        overrides.get(tid),
                        args.force,
                        year_cache,
                        not args.no_year_lookup,
                    )
                    pre_window.append((idx, tid, label, fut))

            def _drain_post(max_in_flight: int) -> None:
                while len(post_window) > max_in_flight:
                    p_idx, p_lbl, p_t0, p_fut, p_sw = post_window.pop(0)
                    _finish_export(p_fut, p_idx, total_n, p_lbl, p_t0, vocal_switched=p_sw)

            _refill_pre()
            while pre_window:
                idx, tid, label, pre_fut = pre_window.pop(0)
                _refill_pre()
                try:
                    status, payload = pre_fut.result()
                except Exception as exc:
                    errors += 1
                    print(f"[{idx:04d}/{total_n:04d}] {label} — ERREUR prep: {exc}", file=sys.stderr, flush=True)
                    continue

                done_ids.add(tid)
                newly_handled += 1
                if status == "excluded":
                    print(f"[{idx:04d}/{total_n:04d}] {label} — exclu (override)", flush=True)
                    continue
                if status == "cached":
                    entry = payload
                    entries_by_id[entry["id"]] = entry
                    chain = " -> ".join(s["instrument"] for s in entry["steps"])
                    yr_tag = f" | {entry['year']}" if entry.get("year") else ""
                    print(
                        f"[{idx:04d}/{total_n:04d}] {label} — {len(entry['steps'])} étapes ({chain}) | {entry['duration']}s @ {entry['start_sec']}s{yr_tag} [cache]",
                        flush=True,
                    )
                    continue

                # Drain any already-finished exports so progress prints smoothly
                while post_window and post_window[0][3].done():
                    p_idx, p_lbl, p_t0, p_fut, p_sw = post_window.pop(0)
                    _finish_export(p_fut, p_idx, total_n, p_lbl, p_t0, vocal_switched=p_sw)
                _drain_post(3)

                t0_gpu = time.perf_counter()
                try:
                    gpu_out = _separate_track_gpu(payload, vocal_fn, inst_fn)
                except Exception as exc:
                    errors += 1
                    print(f"[{idx:04d}/{total_n:04d}] {label} — ERREUR GPU: {exc}", file=sys.stderr, flush=True)
                    continue

                exp_fut = post_pool.submit(_export_track_cpu, payload, gpu_out, args.out)
                post_window.append((idx, label, t0_gpu, exp_fut, bool(gpu_out.get("vocal_switched"))))

            _drain_post(0)
            cat_path = write_catalog(args.out, list(entries_by_id.values()))
            if not args.watch:
                break

            if newly_handled == 0 and skipped_active == 0:
                idle_passes += 1
                if idle_passes >= 3:
                    print("\nFin du mode watch : 3 passes consécutives sans nouveau téléchargement.", flush=True)
                    break
                print(f"En attente de nouveaux téléchargements (passe vide {idle_passes}/3, pause 20s)...", flush=True)
            else:
                idle_passes = 0
                print(f"Fin passe #{pass_num} : {len(entries_by_id)} prêts, {skipped_active} en cours de téléchargement — rescan dans 20s...", flush=True)
            time.sleep(20.0)

    entries = list(entries_by_id.values())
    flagged = [e for e in entries if e.get("quality_warning")]
    print(f"\nTerminé : {len(entries)} titre(s) prêts dans {cat_path} ({errors} erreur(s), {len(flagged)} alerte(s) qualité source).", flush=True)
    if flagged:
        print("Alertes qualité source (fichiers d'origine sourds/compressés) :", flush=True)
        for e in flagged:
            lbl = f"{e['artist']} - {e['title']}" if args.show_titles else e["id"]
            print(f"  - {lbl} : {e['quality_warning']}", flush=True)
    return 0 if errors == 0 else 2


if __name__ == "__main__":
    raise SystemExit(main())
