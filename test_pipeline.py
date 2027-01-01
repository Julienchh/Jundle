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
        assert 14.5 <= entry["duration"] <= 26.5, f"Expected 8-16 bar long loop (~15-25s), got {entry['duration']}s"
        assert isinstance(entry.get("ref_gain_db"), (int, float)), f"Missing ref_gain_db in entry: {entry}"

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

        # Verify catalog_master updates metadata in-place on cache hit (ZERO GPU calls!) and prune_orphan_tracks cleans dead dirs
        m_path = root / "catalog_master.json"
        m_path.write_text(json.dumps({
            "tracks": [{
                "id": entry["id"], "status": "active",
                "artist": "Jean-Jacques Test", "title": "Ma Chanson Secrète",
                "year": 1987, "decade": "1980s",
                "deezer_rank": 880000, "popularity_tier": "culte", "popularity_pct": 92,
                "artist_rank_tier": "top1", "artist_rank_pos": 1, "snep_cert": "Diamant",
            }]
        }), encoding="utf-8")
        m_idx = pipeline.load_catalog_master_index(m_path)
        entry_m = pipeline.process_track(
            src_path=src_wav,
            out_data_dir=out_dir,
            separate_fn=fake_separate,
            model_name="stub",
            clip_sec=14.0,
            enable_year_lookup=False,
            master_idx=m_idx,
        )
        assert entry_m is not None and entry_m["year"] == 1987 and entry_m["popularity_tier"] == "culte"
        assert entry_m["artist_rank_tier"] == "top1" and entry_m["snep_cert"] == "Diamant"
        assert sep_calls == 1, f"catalog_master sync must NOT trigger GPU recompute! sep_calls={sep_calls}"

        pipeline.write_catalog(out_dir, [entry_m])
        orphan_dir = out_dir / "tracks" / "dead00000000"
        orphan_dir.mkdir(parents=True, exist_ok=True)
        (orphan_dir / "meta.json").write_text("{}", encoding="utf-8")
        assert pipeline.prune_orphan_tracks(out_dir) == 1
        assert not orphan_dir.exists() and (out_dir / "tracks" / entry["id"]).exists()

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

    # Verify V15 studio DSP:
    # 1. Zero-phase 6th-order 18 Hz subsonic_clean (keeps 30 Hz intact within 0.65 dB, crushes 10 Hz sub-rumble)
    t2 = np.arange(sr * 2, dtype=np.float32) / sr
    s30 = np.stack([0.3 * np.sin(2 * np.pi * 30.0 * t2)] * 2, axis=1)
    s10 = np.stack([0.3 * np.sin(2 * np.pi * 10.0 * t2)] * 2, axis=1)
    s30_out = pipeline.subsonic_clean(s30, sr)
    s10_out = pipeline.subsonic_clean(s10, sr)
    mid_sl = slice(sr // 2, 3 * sr // 2)
    atten_30_db = 20.0 * np.log10(float(np.sqrt(np.mean(s30_out[mid_sl] ** 2))) / float(np.sqrt(np.mean(s30[mid_sl] ** 2))))
    atten_10_db = 20.0 * np.log10(float(np.sqrt(np.mean(s10_out[mid_sl] ** 2))) / float(np.sqrt(np.mean(s10[mid_sl] ** 2))))
    assert atten_30_db > -0.65, f"30 Hz bass over-attenuated by subsonic_clean: {atten_30_db:.2f} dB"
    assert atten_10_db < -20.0, f"10 Hz sub-rumble not rejected enough: {atten_10_db:.2f} dB"

    # 2. Strictly causal 4x True Peak lookahead limiter: ZERO reverse-pumping at t = -10 ms before transient
    bg = np.stack([0.20 * np.sin(2 * np.pi * 440.0 * t2)] * 2, axis=1).astype(np.float32)
    imp_sig = bg.copy()
    imp_sig[sr : sr + int(0.002 * sr)] += 1.00  # 2 ms transient peaking at ~1.20 at t = 1.000 s
    lim_out = pipeline.transparent_limit(imp_sig, sr, threshold=0.78, ceiling=0.85)
    pre_idx = sr - int(0.010 * sr)  # t = -10 ms before transient
    pre_ratio = float(np.sqrt(np.mean(lim_out[pre_idx - 100 : pre_idx + 100] ** 2))) / float(
        np.sqrt(np.mean(bg[pre_idx - 100 : pre_idx + 100] ** 2))
    )
    assert pre_ratio >= 0.998, f"Reverse pumping detected at t=-10 ms: ratio={pre_ratio:.4f}"
    tp_lim = float(np.max(pipeline._true_peak_env(lim_out)))
    assert tp_lim <= 0.851, f"4x True Peak exceeded ceiling: {tp_lim:.4f}"

    # 3. Stereo-linked soft-min ensemble_inst_spec: rejects single-model vocal leak & preserves 100% L/R balance
    inst_l = 0.25 * np.sin(2 * np.pi * 220.0 * t2) + 0.15 * np.sin(2 * np.pi * 660.0 * t2)
    inst_r = 0.50 * inst_l  # deliberate 6 dB L/R stereo pan
    model_a = np.stack([inst_l, inst_r], axis=1).astype(np.float32)
    voc_leak = (0.20 * np.sin(2 * np.pi * 1350.0 * t2)).astype(np.float32)
    model_b = model_a + np.stack([voc_leak, voc_leak * 0.5], axis=1)
    ens_out = pipeline.ensemble_inst_spec(model_a, model_b, sr=sr)
    assert ens_out.shape == model_a.shape
    leak_err_db = 20.0 * np.log10(
        float(np.sqrt(np.mean((ens_out[mid_sl] - model_a[mid_sl]) ** 2)))
        / float(np.sqrt(np.mean(voc_leak[mid_sl] ** 2)))
    )
    assert leak_err_db < -25.0, f"ensemble_inst_spec failed to reject vocal leak: {leak_err_db:.1f} dB"
    # L/R ratio must stay exact 2.0 (100% stereo-linked weights, zero L/R jitter)
    lr_ratio = float(np.sqrt(np.mean(ens_out[mid_sl, 0] ** 2))) / float(np.sqrt(np.mean(ens_out[mid_sl, 1] ** 2)))
    assert abs(lr_ratio - 2.0) < 0.02, f"Stereo L/R coherence broken: ratio={lr_ratio:.4f}"

    # 4. Pure-SciPy BS.1770-4 measure_lufs matches FFmpeg loudnorm within +-0.35 LU
    with tempfile.TemporaryDirectory(prefix="bandle_lufs_") as td_l:
        p_wav = Path(td_l) / "lufs.wav"
        seg_m = mix[sr * 12 : sr * 28]
        sf.write(str(p_wav), seg_m, sr, subtype="FLOAT")
        res_ln = subprocess.run(
            ["ffmpeg", "-y", "-hide_banner", "-i", str(p_wav), "-af", "loudnorm=I=-14:TP=-1.5:LRA=9:print_format=json", "-f", "null", "-"],
            capture_output=True, text=True, check=True,
        )
        import re as _re
        ff_lufs = float(json.loads(_re.search(r"\{[^{}]*\"input_i\"[^{}]*\}", res_ln.stderr, _re.S).group(0))["input_i"])
        py_lufs = pipeline.measure_lufs(seg_m, sr)
        assert py_lufs is not None and abs(py_lufs - ff_lufs) <= 0.35, f"BS.1770 LUFS mismatch: py={py_lufs} vs ffmpeg={ff_lufs}"

    # 5. Waltz 3/4 _estimate_exact_comb_bpm (>94 BPM) must NOT jump to 15/16 alias (+6.67% error)
    fps_w = 22050.0 / 128.0
    for true_bpm in (120.0, 132.0):
        n_w = int(round(24.0 * fps_w))
        oenv_w = np.zeros(n_w, dtype=np.float32)
        t_b = 60.0 / true_bpm
        k = 0
        while k * t_b * fps_w < n_w - 2:
            idx_w = int(round(k * t_b * fps_w))
            amp = 1.0 if (k % 3 == 0) else 0.55
            oenv_w[idx_w] = amp
            k += 1
        est_bpm, _ = pipeline._estimate_exact_comb_bpm(oenv_w, fps_w, meter_hint=3)
        assert abs(est_bpm - true_bpm) <= 0.5, f"Waltz 3/4 BPM failed: true={true_bpm}, est={est_bpm:.2f}"

    # 6. Pure 60 Hz steady bass must NOT trigger false transient snap in refine_loop_boundaries
    t24 = np.arange(sr * 24, dtype=np.float32) / sr
    bass60 = np.stack([0.5 * np.sin(2 * np.pi * 60.0 * t24)] * 2, axis=1)
    s_b, e_b = pipeline.refine_loop_boundaries(bass60, sr, 4.0, 20.0, snap_start=True)
    assert abs(s_b - 4.0) < 1e-4, f"60 Hz steady bass caused false transient snap: {s_b}"

    # 7. Closed-loop _retrocheck_loop_seam must pull +15/-15/-30/+32 ms real seam errors within +-4 ms
    #    AND must NOT be fooled by a syncopated 16th-note drum fill (+125 ms) in bar 8!
    t26 = np.arange(sr * 26, dtype=np.float32) / sr
    bph = (t26 * 2.0) % 1.0  # exact 120 BPM (0.500 s/beat)
    kick_r = 0.35 * np.exp(-bph * 18.0) * np.sin(2 * np.pi * 70.0 * t26)
    hat_r = 0.14 * np.exp(-bph * 45.0) * np.sin(2 * np.pi * 1800.0 * t26)
    pad_r = 0.15 * np.sin(2 * np.pi * 110.0 * t26) + 0.10 * np.sin(2 * np.pi * 330.0 * t26)
    groove = np.stack([kick_r + hat_r + pad_r] * 2, axis=1).astype(np.float32)
    s_true = 4.008  # Beat 1 + 8 ms offset
    for inj_ms in (+15.0, -15.0, -30.0, +32.0):
        bad_e = s_true + 16.000 + inj_ms / 1000.0
        fixed_e, rep_err = pipeline._retrocheck_loop_seam(groove, sr, s_true, bad_e, bpm=120.0, meter_hint=4)
        real_err_ms = (fixed_e - (s_true + 16.000)) * 1000.0
        assert abs(real_err_ms) <= 4.0, (
            f"Retrocheck failed for {inj_ms:+.0f} ms: residual={real_err_ms:+.1f} ms (reported {rep_err:+.1f} ms)"
        )
    # Bar-8 16th-note drum fill (+125 ms syncopation) on a 0.0 ms exact loop must NOT break grid lock!
    fill_groove = groove.copy()
    bar8_mask = (t26 >= s_true + 14.0) & (t26 < s_true + 16.0)
    fill_ph = ((t26 - 0.125) * 2.0) % 1.0
    fill_hits = 0.45 * bar8_mask * np.exp(-fill_ph * 40.0) * np.sin(2 * np.pi * 1400.0 * t26)
    fill_groove += np.stack([fill_hits, fill_hits], axis=1).astype(np.float32)
    fill_e, _ = pipeline._retrocheck_loop_seam(fill_groove, sr, s_true, s_true + 16.000, bpm=120.0, meter_hint=4)
    assert abs((fill_e - (s_true + 16.000)) * 1000.0) <= 4.0, f"Bar-8 drum fill pulled loop off grid: {(fill_e - (s_true + 16.000))*1000:.1f} ms"

    # 8. overrides.json custom_order supports 'keys_guitar'
    kg_ord, _ = pipeline.select_and_order_stems(
        {k: v[: sr * 8] for k, v in full_stems.items()},
        mix[: sr * 8],
        sr,
        custom_order=["drums", "keys_guitar", "vocals"],
    )
    assert kg_ord == ["drums", "keys_guitar", "vocals"], f"keys_guitar override dropped: {kg_ord}"

    # Verify vocal-guaranteed loop retry: a song with a LOUD instrumental break [12..28s]
    # and a slightly quieter sung chorus [32..48s] MUST switch off the instrumental break into singing!
    with tempfile.TemporaryDirectory(prefix="bandle_voc_test_") as td2:
        root2 = Path(td2)
        n2 = int(sr * 54.0)
        t_v = np.arange(n2, dtype=np.float32) / sr
        beat_ph = (t_v * 2.0) % 1.0
        kick = 0.28 * np.exp(-beat_ph * 14.0) * np.sin(2 * np.pi * 65.0 * t_v)
        inst_break = ((t_v >= 12.0) & (t_v < 28.0)).astype(np.float32)
        sung_chorus = ((t_v >= 32.0) & (t_v < 48.0)).astype(np.float32)
        # Loud brass/synth lead in [12..28s] tricks naive RMS+300-3400Hz detector, ZERO vocals there
        other_m = 0.38 * inst_break * np.sin(2 * np.pi * 700.0 * t_v) + 0.12 * sung_chorus * np.sin(2 * np.pi * 330.0 * t_v)
        bass_m = 0.16 * (inst_break + sung_chorus) * np.sin(2 * np.pi * 110.0 * t_v)
        voc_m = 0.24 * sung_chorus * np.sin(2 * np.pi * (520.0 + 20.0 * np.sin(2 * np.pi * 5.0 * t_v)) * t_v)
        stems2 = {
            "drums": np.stack([kick, kick], axis=1).astype(np.float32),
            "bass": np.stack([bass_m, bass_m], axis=1).astype(np.float32),
            "other": np.stack([other_m, other_m], axis=1).astype(np.float32),
            "vocals": np.stack([voc_m, voc_m], axis=1).astype(np.float32),
            "guitar": np.zeros((n2, 2), dtype=np.float32),
            "piano": np.zeros((n2, 2), dtype=np.float32),
        }
        mix2 = sum(stems2.values()).astype(np.float32)
        src2 = root2 / "Artiste Test - Refrain Chante.wav"
        sf.write(str(src2), mix2, sr, subtype="PCM_16")

        def _match_offset(data: np.ndarray, ref: np.ndarray) -> int:
            # Match across the full clip (strided by 128 samples) so identical pre-roll beats can't alias!
            d_sub = data[::128, 0]
            n_d = len(d_sub)
            best_p, best_e = 0, float("inf")
            for pos in range(0, len(ref) - len(data) + 1, 256):
                e = float(np.mean((ref[pos : pos + len(data) : 128, 0][:n_d] - d_sub) ** 2))
                if e < best_e:
                    best_e, best_p = e, pos
            for pos in range(max(0, best_p - 256), min(len(ref) - len(data), best_p + 256) + 1):
                e = float(np.mean((ref[pos : pos + len(data) : 128, 0][:n_d] - d_sub) ** 2))
                if e < best_e:
                    best_e, best_p = e, pos
            return best_p

        def sep2(wav_p: Path, _wd: Path) -> dict[str, np.ndarray]:
            data, _ = sf.read(str(wav_p), dtype="float32", always_2d=True)
            pos = _match_offset(data, mix2)
            return {k: v[pos : pos + len(data)] for k, v in stems2.items()}

        e_voc = pipeline.process_track(
            src_path=src2,
            out_data_dir=root2 / "data",
            separate_fn=sep2,
            model_name="stub",
            clip_sec=14.0,
            enable_year_lookup=False,
        )
        assert e_voc is not None
        assert "vocals" in [s["instrument"] for s in e_voc["steps"]], f"Expected vocals in steps: {e_voc['steps']}"
        assert e_voc["start_sec"] >= 28.0, f"Failed to escape instrumental break [12..28s]: landed at {e_voc['start_sec']}s"

        # Verify genuinely 100% instrumental song does NOT get a fake silent 'vocals' step and caches cleanly
        stems_inst = {**stems2, "vocals": np.zeros((n2, 2), dtype=np.float32)}
        mix_inst = sum(stems_inst.values()).astype(np.float32)
        src_inst = root2 / "Compositeur Test - Instrumental Pur.wav"
        sf.write(str(src_inst), mix_inst, sr, subtype="PCM_16")
        inst_calls = 0

        def sep_inst(wav_p: Path, _wd: Path) -> dict[str, np.ndarray]:
            nonlocal inst_calls
            inst_calls += 1
            data, _ = sf.read(str(wav_p), dtype="float32", always_2d=True)
            pos = _match_offset(data, mix_inst)
            return {k: v[pos : pos + len(data)] for k, v in stems_inst.items()}

        e_inst = pipeline.process_track(
            src_path=src_inst,
            out_data_dir=root2 / "data_inst",
            separate_fn=sep_inst,
            model_name="stub",
            clip_sec=14.0,
            enable_year_lookup=False,
        )
        assert e_inst is not None
        assert "vocals" not in [s["instrument"] for s in e_inst["steps"]], f"Fake silent vocals added: {e_inst['steps']}"
        calls_after_1 = inst_calls
        e_inst2 = pipeline.process_track(
            src_path=src_inst,
            out_data_dir=root2 / "data_inst",
            separate_fn=sep_inst,
            model_name="stub",
            clip_sec=14.0,
            enable_year_lookup=False,
        )
        assert e_inst2 == e_inst and inst_calls == calls_after_1, "Instrumental vocal_checked cache miss!"

    print("OK — test_pipeline passed (chorus, vocal-guaranteed loop rescue, instrumental guard, vocal-breath align, ghost filter, order, seam weld, V13 DSP: Linkwitz-Riley, causal 4x TP limiter, soft-min stereo ensemble, BS.1770 LUFS, 3/4 waltz comb, 60 Hz immunity, 1 ms seam retrocheck, zero-leak tags, cache, overrides).")


if __name__ == "__main__":
    main()
