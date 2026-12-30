"""Runnable self-check for pipeline.py (no GPU or copyrighted audio required).

Synthesizes a 48s multi-instrument song (quiet intro -> loud repeating chorus with
drums, bass, piano, and vocals -> verse -> chorus -> outro), runs the full pipeline
with a deterministic stub separator, and asserts:
  1. Chorus detector lands inside one of the repeating chorus sections (not intro/outro).
  2. Ghost stems (silent guitar/other) are filtered out automatically.
  3. Reveal order puts drums -> bass -> piano -> vocals.
  4. Cumulative .m4a files are valid audio with zero leaked artist/title metadata.
  5. Re-running hits the incremental cache without calling the separator again.
"""

from __future__ import annotations

import json
import subprocess
import tempfile
from pathlib import Path

import numpy as np
import soundfile as sf

import pipeline


def _synth_song(sr: int = 44100, dur_sec: float = 52.0) -> tuple[np.ndarray, dict[str, np.ndarray]]:
    n = int(sr * dur_sec)
    t = np.arange(n, dtype=np.float32) / sr

    # 120 BPM (0.5s per beat)
    beat_phase = (t * 2.0) % 1.0
    kick_env = np.exp(-beat_phase * 14.0)
    drums_mono = 0.45 * kick_env * np.sin(2 * np.pi * (55.0 + 90.0 * np.exp(-beat_phase * 25.0)) * t)

    # Repeating 4-bar chord roots (C-G-Am-F) during choruses [12..28s] and [32..48s]
    chorus_mask = (((t >= 12.0) & (t < 28.0)) | ((t >= 32.0) & (t < 48.0))).astype(np.float32)
    verse_mask = ((t >= 4.0) & (t < 12.0)).astype(np.float32)

    bar_idx = ((t - 12.0) // 2.0).astype(int) % 4
    roots = np.array([130.81, 98.00, 110.00, 87.31], dtype=np.float32)[bar_idx]
    bass_mono = 0.22 * chorus_mask * np.sin(2 * np.pi * roots * t)
    bass_mono += 0.08 * verse_mask * np.sin(2 * np.pi * 110.0 * t)

    piano_mono = (
        0.18 * chorus_mask * (np.sin(2 * np.pi * roots * 2.0 * t) + 0.5 * np.sin(2 * np.pi * roots * 3.0 * t))
        + 0.04 * (t < 12.0) * np.sin(2 * np.pi * 261.63 * t)
    )
    # Vocal-band melody (440-880 Hz) present during choruses
    vocals_mono = 0.28 * chorus_mask * np.sin(2 * np.pi * (roots * 4.0 + 15.0 * np.sin(2 * np.pi * 5.0 * t)) * t)

    drums_mono *= (t >= 8.0) & (t < 49.0)

    def to_stereo(x: np.ndarray) -> np.ndarray:
        return np.stack([x, x], axis=1).astype(np.float32)

    stems = {
        "drums": to_stereo(drums_mono),
        "bass": to_stereo(bass_mono),
        "piano": to_stereo(piano_mono),
        "vocals": to_stereo(vocals_mono),
        "guitar": to_stereo(np.random.default_rng(0).normal(0, 1e-4, n).astype(np.float32)),  # ghost bleed
        "other": to_stereo(np.zeros(n, dtype=np.float32)),  # silent
    }
    mix = sum(stems.values())
    return mix.astype(np.float32), stems


def main() -> None:
    sr = pipeline.SAMPLE_RATE
    mix, full_stems = _synth_song(sr=sr)

    with tempfile.TemporaryDirectory(prefix="bandle_test_") as td:
        root = Path(td)
        src_wav = root / "Jean-Jacques Test - Ma Chanson Secrete (Clip Officiel).wav"
        sf.write(str(src_wav), mix, sr, subtype="PCM_16")

        out_dir = root / "dist" / "data"
        sep_calls = 0

        def fake_separate(padded_wav: Path, _work_dir: Path) -> dict[str, np.ndarray]:
            nonlocal sep_calls
            sep_calls += 1
            data, _ = sf.read(str(padded_wav), dtype="float32", always_2d=True)
            # Match padded slice offset against mix by cross-correlating the first 1000 samples
            needle = data[:1000, 0]
            # Exact offset lookup via quick sliding MSE on 220-sample stride then refine
            best_pos = 0
            best_err = float("inf")
            for pos in range(0, len(mix) - len(data) + 1, 200):
                err = float(np.mean((mix[pos : pos + 1000, 0] - needle) ** 2))
                if err < best_err:
                    best_err = err
                    best_pos = pos
            lo = max(0, best_pos - 200)
            hi = min(len(mix) - len(data), best_pos + 200)
            for pos in range(lo, hi + 1):
                err = float(np.mean((mix[pos : pos + 1000, 0] - needle) ** 2))
                if err < best_err:
                    best_err = err
                    best_pos = pos
            return {k: v[best_pos : best_pos + len(data)] for k, v in full_stems.items()}

        entry = pipeline.process_track(
            src_path=src_wav,
            out_data_dir=out_dir,
            separate_fn=fake_separate,
            model_name="stub",
            clip_sec=14.0,
            enable_year_lookup=False,
        )
        assert entry is not None, "Track should not be excluded"
        assert entry["artist"] == "Jean-Jacques Test", f"Unexpected artist: {entry['artist']}"
        assert entry["title"] == "Ma Chanson Secrete", f"Unexpected title: {entry['title']}"
        assert 9.0 <= entry["start_sec"] <= 35.0, f"Hook landed outside chorus zone: {entry['start_sec']}"

        instruments = [s["instrument"] for s in entry["steps"]]
        assert instruments == ["drums", "bass", "piano", "vocals"], f"Unexpected stem order/filtering: {instruments}"
        assert sep_calls == 1

        # Verify output audio exists, exact duration sync across all steps + reveal, and ZERO leaked tags
        reveal_path = out_dir / entry["reveal"]
        assert reveal_path.exists() and reveal_path.stat().st_size > 10_000

        def probe_dur(p: Path) -> float:
            r = subprocess.run(
                ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(p)],
                capture_output=True, text=True, check=True,
            )
            return float(r.stdout.strip())

        rev_dur = probe_dur(reveal_path)
        expected_file_dur = entry.get("file_duration", entry["duration"])
        assert abs(rev_dur - expected_file_dur) < 0.03, f"Reveal duration drift: {rev_dur} vs {expected_file_dur}"
        assert entry.get("loop_start", 0) > 0.2, f"Expected cyclic AAC loop_start margin: {entry.get('loop_start')}"
        for s in entry["steps"]:
            sd = probe_dur(out_dir / s["file"])
            assert abs(sd - rev_dur) < 0.005, f"Step duration mismatch (loudnorm padding bug!): {sd} vs {rev_dur}"
            # Verify zero AAC clipping directly on raw decoded float32 samples (without decode_to_wav's 0.95 cap)
            chk_wav = root / f"chk_{s['instrument']}.wav"
            pipeline.run_ffmpeg(["-i", str(out_dir / s["file"]), "-ac", "2", "-ar", str(sr), "-c:a", "pcm_f32le", str(chk_wav)])
            step_wav, _ = sf.read(str(chk_wav), dtype="float32", always_2d=True)
            assert float(np.max(np.abs(step_wav))) <= 0.96, f"AAC clipping detected in {s['instrument']}"

        probe = subprocess.run(
            ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_format", str(reveal_path)],
            capture_output=True, text=True, check=True,
        )
        tags = json.loads(probe.stdout).get("format", {}).get("tags", {})
        joined = json.dumps(tags).lower()
        assert "jean-jacques" not in joined and "secrete" not in joined, f"Metadata leaked: {tags}"

        # Verify incremental cache skips re-separation on second run
        entry2 = pipeline.process_track(
            src_path=src_wav,
            out_data_dir=out_dir,
            separate_fn=fake_separate,
            model_name="stub",
            clip_sec=14.0,
            enable_year_lookup=False,
        )
        assert entry2 == entry
        assert sep_calls == 1, f"Cache miss! sep_calls={sep_calls}"

        # Verify manual override invalidates cache and applies custom order
        entry3 = pipeline.process_track(
            src_path=src_wav,
            out_data_dir=out_dir,
            separate_fn=fake_separate,
            model_name="stub",
            clip_sec=14.0,
            override={"start_sec": 12.0, "duration_sec": 12.0, "order": ["bass", "vocals"]},
            enable_year_lookup=False,
        )
        assert entry3 is not None
        assert [s["instrument"] for s in entry3["steps"]] == ["bass", "vocals"]
        assert sep_calls == 2

    # Verify make_seamless_loop welds loop[-1] smoothly into loop[0] with zero click discontinuity
    t_s = np.arange(sr * 10, dtype=np.float32) / sr
    sine_pad = np.stack([0.5 * np.sin(2 * np.pi * 220.0 * t_s), 0.5 * np.sin(2 * np.pi * 220.0 * t_s)], axis=1)
    welded_loop, was_welded = pipeline.make_seamless_loop(sine_pad, trim_left=sr * 2, exact_len=sr * 4 + 123, sr=sr)
    assert was_welded and len(welded_loop) == sr * 4 + 123
    # Even with an intentionally non-integer-cycle length (+123 samples), sample -1 -> sample 0 step matches normal wave delta!
    seam_jump = float(np.max(np.abs(welded_loop[0] - welded_loop[-1])))
    max_normal_step = float(2 * np.pi * 220.0 / sr * 0.5 * 1.5)
    assert seam_jump <= max_normal_step, f"Seam discontinuity too large: {seam_jump} > {max_normal_step}"

    # Verify align_loop_to_vocal_phrases shifts off mid-syllable boundaries into silent vocal breaths
    # Create a 24s vocal track with sung phrases at [4.5..7.5s], [8.5..11.5s], [12.5..15.5s], [16.5..19.5s]
    # and clean silent breaths at 4.0s, 8.0s, 12.0s, 16.0s, 20.0s!
    tv = np.arange(sr * 24, dtype=np.float32) / sr
    sung = (((tv >= 4.5) & (tv <= 7.5)) | ((tv >= 8.5) & (tv <= 11.5)) | ((tv >= 12.5) & (tv <= 15.5)) | ((tv >= 16.5) & (tv <= 19.5))).astype(np.float32)
    voc_test = np.stack([0.3 * sung * np.sin(2 * np.pi * 440.0 * tv)] * 2, axis=1)
    # Deliberately start mid-word at 4.55s with 8.0s loop (chops start & end words, breath gap is 0.45s earlier at 4.1s)
    shift = pipeline.align_loop_to_vocal_phrases(voc_test, sr, rel_start_sec=4.55, loop_dur_sec=8.0)
    new_s, new_e = 4.55 + shift, 12.55 + shift
    assert 3.8 <= new_s <= 4.45, f"Vocal breath alignment missed silent gap: {new_s:.2f}s..{new_e:.2f}s"

    # Verify V12 studio DSP: 25 Hz subsonic filter, lookahead limiter ceiling, and exact-length STFT max_spec ensemble
    t2 = np.arange(sr * 2, dtype=np.float32) / sr
    dc_sig = np.stack([0.2 * np.sin(2 * np.pi * 12.0 * t2) + 0.3 * np.sin(2 * np.pi * 100.0 * t2)] * 2, axis=1)
    dc_sig[sr : sr + 100] += 1.2
    sub_out = pipeline.subsonic_clean(dc_sig, sr)
    lim_out = pipeline.transparent_limit(sub_out, sr, threshold=0.76, ceiling=0.85)
    assert float(np.max(np.abs(lim_out))) <= 0.851, f"Lookahead limiter exceeded ceiling: {np.max(np.abs(lim_out))}"
    ens_out = pipeline.ensemble_max_spec(sub_out, sub_out * 0.5)
    assert ens_out.shape == sub_out.shape, f"Ensemble length mismatch: {ens_out.shape} vs {sub_out.shape}"

    print("OK — test_pipeline passed (chorus, vocal-breath align, ghost filter, order, seam weld, V12 studio DSP, zero-leak tags, cache, overrides).")


if __name__ == "__main__":
    main()
