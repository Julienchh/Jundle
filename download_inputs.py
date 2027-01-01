"""Download original studio-quality MP3s from catalog_master.json or input.json into per-artist folders.

Guards against lives, concerts, acoustic/orchestral/piano sessions, speed-ups, demos,
cover-band compilations, music-video clips, muffled audio, and late re-recordings via 4 zero-key
guardrails (+ optional 5th guardrail via fpcalc/AcoustID when ACOUSTID_API_KEY is set in .env):
  1. Album-targeted quoted "Provided to YouTube" search
  2. Duration lock against canonical studio duration (±12s preferred, >35s rejected)
  3. Full YouTube metadata verification (album, artist, ℗ YYYY, audio-only over clip)
  4. Post-download spectral check (<8 kHz / <12 kHz) with automatic candidate fallback
  5. Optional fpcalc + AcoustID fingerprint verification

Usage:
    uv run --with "yt-dlp[default]" python download_inputs.py --self-test
    uv run --with "yt-dlp[default]" python download_inputs.py data/catalog_master.json inputs --workers 4
    uv run --with "yt-dlp[default]" python download_inputs.py data/catalog_master.json inputs --audit-existing
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unicodedata
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

import yt_dlp

try:
    import numpy as _np
except Exception:
    _np = None  # ponytail: spectral FFT check skips cleanly if numpy is absent in a standalone uv run; full .venv always has numpy.

BANNED_TITLE_TOKENS = (
    "live", "concert", "olympia", "zenith", "bercy", "stade de france", "tournee", "en public",
    "archive ina", "ina", "toppop", "top pop", "champs elysees", "ortf", "taratata",
    "alcaline", "trianon", "le film", "multicam", "basique", "c a vous", "quotidien", "onpc",
    "palais des sports", "chatelet", "francofolies", "seine musicale", "dome de paris",
    "un tour ensemble", "tournee 98", "au theatre", "a bercy", "a l olympia",
    "seul en scene", "seul au piano", "maison de la radio", "studio rtl", "black city tour",
    "central tour", "bruel tour", "born rocker tour", "in extremis tour", "arena tour",
    "anniversary version", "10th anniversary",
    "karaoke", "playback", "backing track",
    "cover", "reprise", "parodie", "tribute", "hommage",
    "remix", "remixed", "remisx", "slowed", "reverb", "nightcore", "sped up", "speed up",
    "mashup", "medley", "8d", "afro soul", "ibiza", "yann tiersen",
    "full album", "album complet", "best of", "compilation",
    "reaction", "tutoriel", "tuto", "chords", "accords", "guitar lesson", "piano cover",
    "piano solo", "piano tutorial", "piano version", "piano voix", "session", "making of",
    "duos volatils", "symphonique", "orchestral", "orchestrale", "hasta luego",
    "enfoires", "star academy", "the voice", "generation goldman", "kids choir",
    "unplugged", "acoustique", "acoustic", "vinyl", "version anglaise", "english version",
    "en italien", "italian", "version longue", "long version", "extended", "maxi",
    "maquette", "demo", "demos", "nouvelle version", "new version", "re-recorded",
    "reenregistrement", "version alternative", "duet mix", "c est votre vie", "midi premiere",
)
BANNED_TITLE_EXTRA_RE = re.compile(
    r"\b(in[st]?rumental|version\s+(?:199\d|20\d\d|9\d)|20\d\d\s+version)\b",
    re.I,
)

BANNED_ALBUM_RE = re.compile(
    r"\b("
    r"live|concert|olympia|zenith|bercy|stade|tournee|en public|seul en scene|seul au piano|"
    r"acoustic|acoustique|unplugged|symphonique|orchestral|session|taratata|central tour|"
    r"lys & love|gothique flamboyant|age tendre|autour du blues|studio fan live fan|"
    r"100% concert|demos?\b|in[eé]dits?\b|duos?\b|duos volatils|remix album|\b2bis\b|"
    r"tubes?\s*\d{2}|hits?\s*(?:des\s*)?ann[eé]es|vari[eé]t[eé]\s+fran|vinyles?\s*80|"
    r"playlist\s+nostalgie|meilleur\s+des\s+ann[eé]es|stars?\s*80|party\s*80|"
    r"soir[eé]e\s+dansante|hits?\s+vari[eé]t[eé]|mise\s+[àa]\s+jour|"
    r"studio\s+saint[- ]germain|polnareff\s+chante\s+polnareff|comme\s+si\s+j.?etais\s+la|"
    r"entre\s+elles\s+et\s+moi|50[eè]me\s+anniversaire|20\s+ans\s+d.amour|baladas\s+volumen|"
    r"unforgettable\s+tunes|plutot\s+maxime|c.est\s+la\s+fete\s+des\s+annees"
    r")\b",
    re.I,
)

BANNED_CHANNEL_RE = re.compile(
    r"\b("
    r"ina|karaok|karafun|n oubliez pas|the voice|star academy|taratata|"
    r"france inter|france tv|france tele|toppop|7clouds|rockin 1000|rfm|rtl|"
    r"generation goldman|kids united|sing king|backing|melody|on this day|nostalgie|"
    r"tubes des annees|hits variete|generaton twist|scatsy|zoe francois|tony bredelet"
    r")\b",
    re.I,
)

BUDGET_REISSUE_LABEL_RE = re.compile(
    r"\b(wagram|tube toujours|star evens|target entertainment|nostalgie francaise|acprod)\b",
    re.I,
)

CLIP_RE = re.compile(r"\b(clip|official\s*(?:music\s*)?video|music\s*video|vid[eé]o\s*officielle|videoclip)\b", re.I)
AUDIO_ONLY_RE = re.compile(
    r"\b(audio\s*officiel|official\s*audio|lyric\s*video|lyrics\s*video|paroles|visualizer|remaster|remasterise|remastered)\b",
    re.I,
)
WIN_BAD_CHARS_RE = re.compile(r'[<>:"/\\|?*]+')
YT_ID_RE = re.compile(r"\[([A-Za-z0-9_-]{11})\]\.mp3$", re.I)

ARTIST_ALIASES: dict[str, list[str]] = {
    "m": ["matthieu chedid", "chedid", "m offic", "m topic"],
    "jean jacques goldman": ["goldman", "fredericks"],
    "michel berger": ["berger", "france gall"],
    "france gall": ["gall", "starmania"],
    "telephone": ["telephone", "aubert"],
}

MUSICAL_SLUGS = {
    "m", "starmania", "notre-dame-de-paris", "romeo-et-juliette", "mozart-l-opera-rock",
    "le-roi-soleil", "les-dix-commandements", "cleopatre", "1789-les-amants-de-la-bastille",
    "moliere-l-opera-urbain", "les-demoiselles-de-rochefort",
}


def norm(text: str) -> str:
    s = (text or "").replace("œ", "oe").replace("Œ", "Oe").replace("æ", "ae").replace("Æ", "Ae")
    s = unicodedata.normalize("NFD", s)
    s = "".join(c for c in s if unicodedata.category(c) != "Mn").lower()
    s = re.sub(r"[^a-z0-9]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def slugify(text: str) -> str:
    return norm(text).replace(" ", "-")


def strip_parens(text: str) -> str:
    return re.sub(r"\s*[\(\[][^\)\]]*[\)\]]", "", text or "").strip()


def sanitize_filename(name: str) -> str:
    return WIN_BAD_CHARS_RE.sub(" ", name).strip(" .")


def artist_channel_tokens(artist: str) -> list[str]:
    a_norm = norm(artist)
    tokens = list(ARTIST_ALIASES.get(a_norm, []))
    parts = [p.strip() for p in re.split(r"\s*(?:&|,)\s*", artist) if p.strip()]
    for p in parts:
        pn = norm(p)
        if len(pn) >= 3:
            tokens.append(pn)
        words = [w for w in pn.split() if len(w) >= 4]
        if words:
            tokens.append(words[-1])
    return list(dict.fromkeys(tokens))


def load_year_cache(path: Path | None) -> dict[tuple[str, str], int]:
    out: dict[tuple[str, str], int] = {}
    if not path or not path.exists():
        return out
    raw = json.loads(path.read_text(encoding="utf-8"))
    for k, v in raw.items():
        yr = v if isinstance(v, int) else (v.get("year") if isinstance(v, dict) else None)
        if yr and "||" in k:
            a, t = k.split("||", 1)
            out[(norm(a), norm(t))] = int(yr)
    return out


def title_match_scores(expected_title: str, cand_title: str, artist: str) -> tuple[float, float]:
    """Return (recall, precision) comparing expected title against candidate title."""
    base = strip_parens(expected_title) or expected_title
    exp_norm = norm(base)
    if not exp_norm:
        return (0.0, 0.0)

    cand_clean = strip_parens(cand_title) or cand_title
    cand_norm = norm(cand_clean)
    for tok in sorted(artist_channel_tokens(artist) + [norm(artist)], key=len, reverse=True):
        if len(tok) >= 3:
            cand_norm = re.sub(rf"\b{re.escape(tok)}\b", " ", cand_norm)
    cand_norm = re.sub(r"\s+", " ", cand_norm).strip() or norm(cand_clean)

    exp_toks = [w for w in exp_norm.split() if len(w) >= 3] or exp_norm.split()
    cand_toks = [w for w in cand_norm.split() if len(w) >= 3] or cand_norm.split()
    if not cand_toks:
        return (0.0, 0.0)

    cand_set = set(cand_toks)
    exp_set = set(exp_toks)
    recall = 1.0 if exp_norm in norm(cand_title) else sum(1 for w in exp_toks if w in cand_set) / len(exp_toks)
    precision = sum(1 for w in cand_toks if w in exp_set) / len(cand_toks)
    return (recall, precision)


def has_banned_title_word(cand_norm: str, allowed_norm: str) -> bool:
    for tok in BANNED_TITLE_TOKENS:
        if re.search(rf"\b{re.escape(tok)}\b", cand_norm) and tok not in allowed_norm:
            return True
    for m in BANNED_TITLE_EXTRA_RE.finditer(cand_norm):
        if m.group(0) not in allowed_norm:
            return True
    return False


def load_dotenv(env_path: Path) -> None:
    """Tiny stdlib .env loader (does not overwrite already-set process environment variables)."""
    if not env_path.exists():
        return
    try:
        for raw in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if k and k not in os.environ:
                os.environ[k] = v
    except Exception:
        pass


def load_audio_overrides(path: Path | None) -> dict[str, str]:
    """Load optional manual YouTube video ID overrides from data/overrides.json['audio']."""
    out: dict[str, str] = {}
    if not path or not path.exists():
        return out
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        for k, v in (raw.get("audio") or {}).items():
            if "||" in str(k) and isinstance(v, str) and v.strip():
                ka, kt = str(k).split("||", 1)
                out[f"{norm(ka)}||{norm(kt)}"] = v.strip()
                out[f"{norm(ka)}||{norm(strip_parens(kt))}"] = v.strip()
    except Exception:
        pass
    return out


def spectral_metrics(mp3_path: Path, sr: int = 44100) -> tuple[float, float, str | None]:
    """Exact same FFT bands/thresholds as pipeline.py::assess_source_quality (zero extra deps)."""
    if _np is None:
        return (0.0, 0.0, None)
    cmd = [
        "ffmpeg", "-v", "error", "-i", str(mp3_path),
        "-ac", "1", "-ar", str(sr), "-f", "f32le", "-",
    ]
    res = subprocess.run(cmd, capture_output=True)
    if res.returncode != 0 or not res.stdout:
        return (-99.0, -99.0, "decode failed")
    mono = _np.frombuffer(res.stdout, dtype=_np.float32)
    n = len(mono)
    mid_start = max(0, n // 2 - sr * 10)
    seg = mono[mid_start : min(n, mid_start + sr * 20)]
    if len(seg) < sr:
        return (-99.0, -99.0, "too short")
    spec = _np.abs(_np.fft.rfft(seg)) ** 2
    freqs = _np.fft.rfftfreq(len(seg), 1.0 / sr)
    mid_pow = float(_np.mean(spec[(freqs >= 500.0) & (freqs < 4000.0)]) + 1e-12)
    hf_pow = float(_np.mean(spec[(freqs >= 8000.0) & (freqs < 12000.0)]) + 1e-12)
    vhf_pow = float(_np.mean(spec[(freqs >= 12000.0) & (freqs < 16000.0)]) + 1e-12)
    hf_db = 10.0 * math.log10(hf_pow / mid_pow)
    vhf_db = 10.0 * math.log10(vhf_pow / mid_pow)
    if hf_db < -42.0:
        diag = f"SEVERE <8kHz ({hf_db:.1f} dB)"
    elif vhf_db < -48.0:
        diag = f"COMPRESSED <12kHz ({vhf_db:.1f} dB)"
    else:
        diag = None
    return (round(hf_db, 1), round(vhf_db, 1), diag)


def probe_mp3_info(mp3_path: Path) -> dict[str, Any]:
    """Read duration and ID3 tags (title/artist/album/comment) from a local MP3 via ffprobe."""
    cmd = [
        "ffprobe", "-v", "error", "-show_entries", "format=duration:format_tags",
        "-of", "json", str(mp3_path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0 or not res.stdout:
        return {"duration": 0.0, "tags": {}}
    try:
        fmt = (json.loads(res.stdout).get("format") or {})
        dur = float(fmt.get("duration") or 0.0)
        tags = {k.lower(): str(v) for k, v in (fmt.get("tags") or {}).items()}
        return {"duration": dur, "tags": tags}
    except Exception:
        return {"duration": 0.0, "tags": {}}


def verify_acoustid(
    mp3_path: Path,
    artist: str,
    title: str,
    expected_mbid: str | None = None,
) -> tuple[str, str]:
    """Optional 5th guardrail via fpcalc + AcoustID API (activates automatically when ACOUSTID_API_KEY is set).

    ponytail: optional fingerprint check — gracefully returns ('skipped', ...) when fpcalc or
    ACOUSTID_API_KEY is absent so zero-key workflows stay unaffected.
    """
    api_key = os.environ.get("ACOUSTID_API_KEY", "").strip()
    fpcalc_bin = shutil.which("fpcalc")
    if not api_key or not fpcalc_bin:
        return ("skipped", "no_key_or_fpcalc")
    try:
        fp_res = subprocess.run([fpcalc_bin, "-json", str(mp3_path)], capture_output=True, text=True, timeout=20)
        if fp_res.returncode != 0 or not fp_res.stdout:
            return ("error", "fpcalc_failed")
        fp_data = json.loads(fp_res.stdout)
        dur = int(round(float(fp_data.get("duration") or 0)))
        fp = str(fp_data.get("fingerprint") or "")
        if not dur or not fp:
            return ("error", "empty_fingerprint")

        params = {
            "client": api_key,
            "meta": "recordings+releasegroups",
            "duration": str(dur),
            "fingerprint": fp,
        }
        user_key = os.environ.get("ACOUSTID_USER_KEY", "").strip()
        if user_key:
            params["user"] = user_key
        req = urllib.request.Request(
            "https://api.acoustid.org/v2/lookup",
            data=urllib.parse.urlencode(params).encode("utf-8"),
            headers={"User-Agent": "bandle-fr/1.0"},
        )
        with urllib.request.urlopen(req, timeout=12) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        if payload.get("status") != "ok":
            return ("error", str(payload.get("error") or "api_error"))

        exp_t = norm(strip_parens(title))
        art_toks = artist_channel_tokens(artist)
        best_seen = ""
        for r in payload.get("results") or []:
            if float(r.get("score") or 0) < 0.72:
                continue
            for rec in r.get("recordings") or []:
                rid = str(rec.get("id") or "")
                rt = str(rec.get("title") or "")
                r_arts = " ".join(str(a.get("name") or "") for a in (rec.get("artists") or []))
                if not best_seen and rt:
                    best_seen = f"{r_arts} - {rt}"
                if expected_mbid and rid == expected_mbid:
                    return ("ok", f"mbid_match:{rid}")
                r_norm = norm(strip_parens(rt))
                art_ok = any(tok in norm(r_arts) for tok in art_toks) if art_toks else True
                if art_ok and (exp_t == r_norm or (len(exp_t) >= 5 and (exp_t in r_norm or r_norm in exp_t))):
                    rgs = rec.get("releasegroups") or []
                    all_live = bool(rgs) and all("Live" in (rg.get("secondarytypes") or []) for rg in rgs)
                    if all_live:
                        return ("mismatch", f"acoustid_live:{best_seen}")
                    return ("ok", f"title_match:{rt}")
        if best_seen:
            return ("mismatch", f"acoustid_other:{best_seen}")
        return ("no_match", "unrecognized_fingerprint")
    except Exception as exc:
        return ("error", str(exc))


def verify_full_metadata(
    info: dict[str, Any],
    artist: str,
    expected_title: str,
    orig_year: int | None = None,
    expected_duration: int | None = None,
) -> tuple[bool, str]:
    """Validate full YouTube info dict against live albums, cover bands, duration drift, and late re-recordings."""
    album = info.get("album") or ""
    track = info.get("track") or ""
    yt_title = info.get("title") or ""
    yt_artist = info.get("artist") or info.get("creator") or ""
    channel = info.get("channel") or info.get("uploader") or ""
    desc = info.get("description") or ""
    dur = info.get("duration") or 0
    if dur < 75 or dur > 600:
        return (False, f"bad_dur={dur}")
    if expected_duration and expected_duration >= 75 and abs(dur - expected_duration) > 25:
        return (False, f"bad_dur_delta={dur}vs{expected_duration}")

    allowed = f"{norm(artist)} {norm(expected_title)}"
    for field_name, val in [("track", track), ("title", yt_title)]:
        if val and has_banned_title_word(norm(val), allowed):
            return (False, f"banned_{field_name}:{val}")

    if album:
        alb_n = norm(album)
        m = BANNED_ALBUM_RE.search(alb_n)
        if m and norm(m.group(0)) not in allowed:
            return (False, f"banned_album:{album}")

    if yt_artist and BANNED_CHANNEL_RE.search(norm(yt_artist)):
        return (False, f"banned_artist:{yt_artist}")

    if "provided to youtube" in desc.lower():
        lines = [ln.strip() for ln in desc.splitlines() if ln.strip()]
        head = " | ".join(lines[:4])
        p_line = next((ln for ln in lines if ln.startswith("℗")), "")
        rel_line = next((ln for ln in lines if ln.startswith("Released on:")), "")

        # Reject fake cover bands on Topic uploads
        if slugify(artist) not in MUSICAL_SLUGS:
            tokens = artist_channel_tokens(artist)
            art_blob = norm(f"{yt_artist} {channel} {head}")
            if tokens and not any(tok in art_blob for tok in tokens):
                return (False, f"cover_artist:{yt_artist or channel}")

        # Phonographic copyright year ℗ YYYY check against original release year
        p_m = re.search(r"(19\d\d|20\d\d)", p_line)
        rel_m = re.search(r"(19\d\d|20\d\d)", rel_line)
        p_yr = int(p_m.group(1)) if p_m else None
        rel_yr = int(rel_m.group(1)) if rel_m else None
        is_remaster = bool(re.search(r"remast", f"{yt_title} {track} {album}", re.I))

        if BUDGET_REISSUE_LABEL_RE.search(norm(p_line)) and orig_year and orig_year < 2005:
            if not p_yr or p_yr >= orig_year + 5:
                return (False, f"budget_reissue:{p_line}")

        if orig_year and orig_year < 2015 and not is_remaster:
            if p_yr and p_yr >= orig_year + 6:
                return (False, f"late_phonogram:℗{p_yr} vs {orig_year}")
            if not p_yr and rel_yr and rel_yr >= orig_year + 10 and BANNED_ALBUM_RE.search(norm(album)):
                return (False, f"late_comp:rel={rel_yr} vs {orig_year}")
    elif desc:
        head = desc[:280]
        if re.search(
            r"(enregistr[eé]\s+en\s+public|extrait\s+du\s+live|version\s+live|session\s+piano|"
            r"concert\s+[àa]\s+plus\s+de\s+40|live\s+[àa]\s+l.olympia)",
            head,
            re.I,
        ):
            return (False, "desc_live")

    return (True, "clean")


def score_candidate(
    entry: dict[str, Any],
    artist: str,
    expected_title: str,
    expected_duration: int | None = None,
) -> tuple[float, str] | None:
    vid = entry.get("id")
    title = entry.get("title") or ""
    channel = entry.get("channel") or entry.get("uploader") or ""
    dur = entry.get("duration")
    views = entry.get("view_count") or 0

    if not vid or not title:
        return None
    if dur is None or dur < 75 or dur > 600:
        return None
    if expected_duration and expected_duration >= 75 and abs(dur - expected_duration) > 35:
        return None

    t_norm = norm(title)
    c_norm = norm(channel)
    allowed_norm = f"{norm(artist)} {norm(expected_title)}"

    if has_banned_title_word(t_norm, allowed_norm):
        return None
    if BANNED_CHANNEL_RE.search(c_norm):
        return None
    if "concert" in c_norm or re.search(r"\blive\b", c_norm):
        return None
    if "enfoir" in c_norm and "enfoir" not in allowed_norm:
        return None

    recall, precision = title_match_scores(expected_title, title, artist)
    if recall < 0.70:
        return None

    tokens = artist_channel_tokens(artist)
    is_topic = channel.strip().endswith("- Topic")
    chan_matches = any(tok in c_norm for tok in tokens)

    score = recall * 30.0 + precision * 25.0
    if precision < 0.50:
        score -= 70.0

    reason: list[str] = []
    is_clip = bool(CLIP_RE.search(t_norm))
    is_audio_only = bool(AUDIO_ONLY_RE.search(t_norm)) and not is_clip

    if is_topic and chan_matches:
        score += 140
        reason.append("topic-artist")
    elif is_topic and "various artists" in c_norm:
        score += 100
        reason.append("topic-va")
    elif is_topic:
        score += 50
        reason.append("topic-other")
    elif chan_matches:
        if is_audio_only:
            score += 125
            reason.append("official-audio")
        elif not is_clip:
            score += 120
            reason.append("official-art")
        else:
            # Penalize music-video clips heavily: they often contain non-musical SFX/dialogue
            score += 35
            reason.append("official-clip")
    else:
        score += 5 if is_audio_only else (-45 if is_clip else -15)
        reason.append("unofficial-audio" if is_audio_only else ("unofficial-clip" if is_clip else "unofficial"))

    if is_audio_only:
        score += 15
        reason.append("audio-only")

    if expected_duration and expected_duration >= 75:
        delta = abs(dur - expected_duration)
        if delta <= 12:
            score += 25
            reason.append("dur-lock")
        elif delta > 20:
            score -= 25
            reason.append(f"dur-off-{int(delta)}s")

    score += min(math.log10(max(views, 1)), 8.0)
    return (round(score, 2), "+".join(reason))


def scan_existing_mp3s(out_root: Path) -> tuple[set[tuple[str, str]], set[str]]:
    """Index existing MP3s under out_root by (folder_slug, norm_title) and by YouTube video ID."""
    by_slug_title: set[tuple[str, str]] = set()
    by_id: set[str] = set()
    if not out_root.exists():
        return (by_slug_title, by_id)
    for f in out_root.rglob("*.mp3"):
        if f.stat().st_size < 50_000:
            continue
        m = YT_ID_RE.search(f.name)
        if m:
            by_id.add(m.group(1))
        slug = f.parent.name if f.parent != out_root else ""
        stem = re.sub(r"\s*\[[A-Za-z0-9_-]{11}\]\s*$", "", f.stem)
        if " - " in stem:
            a_part, t_part = stem.split(" - ", 1)
            a_slug = slug or slugify(a_part)
            t_clean = norm(strip_parens(t_part))
            if t_clean:
                by_slug_title.add((a_slug, t_clean))
            t_full = norm(t_part)
            if t_full:
                by_slug_title.add((a_slug, t_full))
    return (by_slug_title, by_id)


def flat_search(query: str, limit: int = 8) -> list[dict[str, Any]]:
    opts = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": "in_playlist",
        "skip_download": True,
        "noplaylist": True,
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(f"ytsearch{limit}:{query}", download=False)
            return list((info or {}).get("entries") or [])
    except Exception:
        return []


def fetch_full_info(vid: str) -> dict[str, Any] | None:
    opts = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "noplaylist": True,
        "js_runtimes": {"node": {"path": None}},
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            return ydl.extract_info(f"https://www.youtube.com/watch?v={vid}", download=False)
    except Exception:
        return None


def resolve_candidates(
    artist: str,
    title: str,
    orig_year: int | None = None,
    original_album: str | None = None,
    expected_duration: int | None = None,
    verify_meta: bool = True,
    exclude_ids: set[str] | None = None,
    max_verified: int = 3,
    forced_vid: str | None = None,
) -> list[dict[str, Any]]:
    """Return up to `max_verified` studio-verified YouTube candidates ranked best-first (audio-only before clips)."""
    slug = slugify(artist)
    if forced_vid:
        info = fetch_full_info(forced_vid) or {}
        return [{
            "slug": slug, "artist": artist, "title": title, "id": forced_vid,
            "yt_title": info.get("title") or title, "channel": info.get("channel") or info.get("uploader") or "override",
            "album": info.get("album") or "", "duration": info.get("duration") or expected_duration,
            "score": 999.0, "reason": "manual-override", "is_mv": False,
        }]

    clean_q_title = strip_parens(title) or title
    yr_hint = f" {orig_year}" if orig_year and orig_year < 2010 else ""
    queries: list[str] = []
    if original_album and not BANNED_ALBUM_RE.search(norm(original_album)):
        queries.append(f'"{clean_q_title}" "{artist}" "{original_album}" "Provided to YouTube"')
    queries += [
        f'"{clean_q_title}" "{artist}" "Provided to YouTube"',
        f"{artist} {clean_q_title}{yr_hint} Provided to YouTube",
        f"{artist} {clean_q_title} Audio officiel",
        f"{artist} {clean_q_title} Official Audio",
        f"{artist} {clean_q_title}",
    ]
    cands: list[tuple[float, str, dict[str, Any]]] = []
    seen_ids: set[str] = set(exclude_ids or set())

    for idx, q in enumerate(queries):
        for e in flat_search(q, limit=8):
            vid = e.get("id")
            if not vid or vid in seen_ids:
                continue
            seen_ids.add(vid)
            scored = score_candidate(e, artist, title, expected_duration=expected_duration)
            if scored is None:
                continue
            cands.append((scored[0], scored[1], e))
        # Short-circuit only when we already have >=2 strong audio-only / Topic candidates
        strong_audio = [x for x in cands if x[0] >= 165 and "clip" not in x[1]]
        if idx <= 1 and len(strong_audio) >= max_verified:
            break
    cands.sort(key=lambda x: x[0], reverse=True)

    if not verify_meta:
        return [
            {
                "slug": slug, "artist": artist, "title": title, "id": e["id"],
                "yt_title": e.get("title"), "channel": e.get("channel") or e.get("uploader"),
                "duration": e.get("duration"), "score": sc, "reason": reason, "is_mv": "clip" in reason,
            }
            for sc, reason, e in cands[:max_verified]
        ]

    audio_verified: list[dict[str, Any]] = []
    clip_verified: list[dict[str, Any]] = []
    for sc, reason, e in cands[:8]:
        info = fetch_full_info(e["id"])
        if not info:
            continue
        ok, _ = verify_full_metadata(
            info, artist, title, orig_year=orig_year, expected_duration=expected_duration
        )
        if not ok:
            continue
        desc_head = (info.get("description") or "")[:180].lower()
        is_mv = "clip" in reason or "music video by " in desc_head or bool(CLIP_RE.search(norm(info.get("title") or "")))
        picked = {
            "slug": slug, "artist": artist, "title": title, "id": e["id"],
            "yt_title": info.get("title"), "channel": info.get("channel") or info.get("uploader"),
            "album": info.get("album") or "", "duration": info.get("duration"),
            "score": sc, "reason": reason, "is_mv": is_mv,
        }
        if not is_mv:
            audio_verified.append(picked)
            if len(audio_verified) >= max_verified:
                break
        else:
            clip_verified.append(picked)
    return (audio_verified + clip_verified)[:max_verified]


def resolve_track(
    artist: str,
    title: str,
    orig_year: int | None = None,
    verify_meta: bool = True,
    original_album: str | None = None,
    expected_duration: int | None = None,
    forced_vid: str | None = None,
) -> dict[str, Any]:
    verified = resolve_candidates(
        artist, title, orig_year=orig_year, original_album=original_album,
        expected_duration=expected_duration, verify_meta=verify_meta, max_verified=3,
        forced_vid=forced_vid,
    )
    if verified:
        best = dict(verified[0])
        best["fallbacks"] = verified[1:]
        return best
    return {
        "slug": slugify(artist), "artist": artist, "title": title,
        "id": None, "score": -1, "reason": "NOT_FOUND", "fallbacks": [],
    }


def download_one(item: dict[str, Any], out_root: Path) -> tuple[str, bool, str]:
    slug = item["slug"]
    artist = item["artist"]
    title = item["title"]
    vid = item["id"]
    out_dir = out_root / slug
    out_dir.mkdir(parents=True, exist_ok=True)

    stem = f"{sanitize_filename(artist)} - {sanitize_filename(title)} [{vid}]"
    final_mp3 = out_dir / f"{stem}.mp3"
    if final_mp3.exists() and final_mp3.stat().st_size > 50_000:
        return (stem, True, "skipped")

    opts = {
        "quiet": True,
        "no_warnings": True,
        "format": "bestaudio/best",
        "noplaylist": True,
        "retries": 4,
        "fragment_retries": 4,
        "js_runtimes": {"node": {"path": None}},
        "outtmpl": str(out_dir / f"{stem}.%(ext)s"),
        "postprocessors": [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "0",
                "nopostoverwrites": False,
            },
            {
                "key": "FFmpegMetadata",
                "add_chapters": False,
                "add_metadata": True,
            },
        ],
        "postprocessor_args": {
            "ffmpegmetadata": ["-metadata", f"artist={artist}", "-metadata", f"title={title}"],
        },
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.download([f"https://www.youtube.com/watch?v={vid}"])
        if not final_mp3.exists() or final_mp3.stat().st_size < 50_000:
            return (stem, False, "output file missing or too small")
        return (stem, True, "ok")
    except Exception as exc:
        return (stem, False, str(exc))


def download_with_guardrails(
    item: dict[str, Any],
    out_root: Path,
    orig_year: int | None = None,
    expected_mbid: str | None = None,
) -> tuple[str, bool, str]:
    """Download candidate with post-download spectral + optional AcoustID auto-fallback across fallbacks."""
    cands = [item] + list(item.get("fallbacks") or [])
    check_spectral = orig_year is None or orig_year >= 1965
    best: tuple[Path, str, float, float, str | None] | None = None

    with tempfile.TemporaryDirectory(prefix="dl_guard_") as td:
        tmp_root = Path(td)
        for cand in cands[:3]:
            if not cand.get("id"):
                continue
            stem, ok, msg = download_one(cand, tmp_root)
            if not ok:
                continue
            mp3_p = tmp_root / cand["slug"] / f"{stem}.mp3"
            hf, vhf, diag = spectral_metrics(mp3_p) if check_spectral else (0.0, 0.0, None)
            aid_st, aid_msg = verify_acoustid(mp3_p, cand["artist"], cand["title"], expected_mbid=expected_mbid)
            if aid_st == "mismatch":
                diag = f"acoustid:{aid_msg}"

            if best is None or (
                (diag is None and best[4] is not None)
                or (diag == best[4] and (hf + vhf) > (best[2] + best[3]))
            ):
                best = (mp3_p, stem, hf, vhf, diag)
            if diag is None:
                break

        if best is None:
            return (f"{item['artist']} - {item['title']}", False, "all candidates failed")

        src_mp3, stem, _, _, diag = best
        dst_dir = out_root / item["slug"]
        dst_dir.mkdir(parents=True, exist_ok=True)
        dst_mp3 = dst_dir / f"{stem}.mp3"
        shutil.move(str(src_mp3), str(dst_mp3))
        return (stem, True, "ok" if diag is None else f"ok_warn:{diag}")


def load_tasks(
    input_json: Path,
    out_root: Path,
    include_proposed: bool = False,
) -> tuple[list[dict[str, Any]], int]:
    """Load missing download tasks from either catalog_master.json or legacy artist-grouped input.json."""
    raw = json.loads(input_json.read_text(encoding="utf-8"))
    existing_keys, _ = scan_existing_mp3s(out_root)
    todo: list[dict[str, Any]] = []
    skipped = 0

    def _enqueue(artist: str, title: str, year: int | None = None, album: str | None = None, duration: int | None = None, mbid: str | None = None) -> None:
        nonlocal skipped
        slug = slugify(artist)
        t_clean = norm(strip_parens(title))
        t_full = norm(title)
        if (slug, t_clean) in existing_keys or (slug, t_full) in existing_keys:
            skipped += 1
            return
        todo.append({
            "artist": artist, "title": title, "year": year,
            "original_album": album or "", "duration_sec": duration, "mbid": mbid or "",
        })

    if isinstance(raw, dict) and isinstance(raw.get("tracks"), list):
        for t in raw["tracks"]:
            if t.get("status") != "active":
                continue
            _enqueue(
                t["artist"], t["title"],
                year=t.get("year"), album=t.get("original_album"),
                duration=t.get("duration_sec"), mbid=t.get("mbid"),
            )
        if include_proposed:
            for p in raw.get("proposed_additions") or []:
                _enqueue(
                    p["artist"], p["title"],
                    album=p.get("original_album"), duration=p.get("duration_sec"),
                )
    elif isinstance(raw, dict):
        for artist, tracks in raw.items():
            if not isinstance(tracks, list):
                continue
            for title in tracks:
                _enqueue(artist, str(title))
    return (todo, skipped)


def audit_existing_mp3s(
    master_path: Path,
    out_root: Path,
    audit_out: Path,
    workers: int = 6,
    check_yt_clips: bool = False,
) -> dict[str, Any]:
    """Audit all active MP3s in inputs/ against catalog_master.json (duration, ID3 tags, spectral, clips, optional fpcalc)."""
    master = json.loads(master_path.read_text(encoding="utf-8"))
    active = [t for t in master.get("tracks", []) if t.get("status") == "active"]

    def _audit_one(t: dict[str, Any]) -> dict[str, Any]:
        rel = t.get("audio_relpath") or ""
        mp3_p = out_root / rel
        if not rel or not mp3_p.exists():
            return {"key": t["key"], "artist": t["artist"], "title": t["title"], "rel": rel, "issues": ["missing_file"]}

        issues: list[str] = []
        info = probe_mp3_info(mp3_p)
        dur = info["duration"]
        tags = info["tags"]
        exp_dur = t.get("duration_sec")
        if exp_dur and exp_dur >= 75 and dur > 0:
            delta = abs(dur - exp_dur)
            if delta > 25:
                issues.append(f"dur_severe:{int(dur)}s_vs_{exp_dur}s")
            elif delta > 15:
                issues.append(f"dur_warn:{int(dur)}s_vs_{exp_dur}s")

        allowed = f"{norm(t['artist'])} {norm(t['title'])}"
        tag_alb = tags.get("album", "")
        tag_tit = tags.get("title", "")
        tag_desc = tags.get("comment", "") or tags.get("description", "")
        if tag_alb and BANNED_ALBUM_RE.search(norm(tag_alb)) and not BANNED_ALBUM_RE.search(allowed):
            issues.append(f"banned_id3_album:{tag_alb}")
        if tag_tit and has_banned_title_word(norm(tag_tit), allowed):
            issues.append(f"banned_id3_title:{tag_tit}")

        is_clip = bool(CLIP_RE.search(norm(tag_tit))) or "music video by " in tag_desc[:220].lower()
        if not is_clip and check_yt_clips and t.get("yt_id") and "provided to youtube" not in tag_desc.lower():
            yt_info = fetch_full_info(t["yt_id"])
            if yt_info:
                dh = (yt_info.get("description") or "")[:200].lower()
                yt_t = yt_info.get("title") or ""
                if "music video by " in dh or CLIP_RE.search(norm(yt_t)):
                    is_clip = True
                ok_m, m_reason = verify_full_metadata(
                    yt_info, t["artist"], t["title"], orig_year=t.get("year"), expected_duration=exp_dur
                )
                if not ok_m:
                    issues.append(f"yt_meta:{m_reason}")
        if is_clip:
            issues.append("music_video_clip")

        yr = t.get("year")
        hf, vhf, spec_diag = (0.0, 0.0, None)
        if not yr or yr >= 1965:
            hf, vhf, spec_diag = spectral_metrics(mp3_p)
            if spec_diag:
                issues.append(f"spectral:{spec_diag}")

        aid_st, aid_msg = verify_acoustid(mp3_p, t["artist"], t["title"], expected_mbid=t.get("mbid"))
        if aid_st == "mismatch":
            issues.append(f"acoustid:{aid_msg}")

        return {
            "key": t["key"], "artist": t["artist"], "title": t["title"], "slug": t["artist_slug"],
            "year": yr, "original_album": t.get("original_album") or "",
            "expected_duration": exp_dur, "actual_duration": round(dur, 1),
            "yt_id": t.get("yt_id") or "", "rel": rel, "hf_db": hf, "vhf_db": vhf,
            "issues": issues,
        }

    print(f"[audit] Auditing {len(active)} active MP3s ({workers} workers, check_yt_clips={check_yt_clips})...", flush=True)
    results: list[dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
        for i, res in enumerate(ex.map(_audit_one, active), 1):
            results.append(res)
            if i % 150 == 0 or i == len(active):
                flagged_n = sum(1 for x in results if x["issues"])
                print(f"  [audit] {i}/{len(active)} | flagged={flagged_n}", flush=True)

    counts: dict[str, int] = {}
    for r in results:
        for iss in r["issues"]:
            k = iss.split(":", 1)[0]
            counts[k] = counts.get(k, 0) + 1
    clean_n = sum(1 for r in results if not r["issues"])
    payload = {
        "total": len(results),
        "clean": clean_n,
        "flagged": len(results) - clean_n,
        "issue_counts": counts,
        "items": [r for r in results if r["issues"]],
    }
    audit_out.parent.mkdir(parents=True, exist_ok=True)
    tmp = audit_out.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, audit_out)
    print(f"[audit] DONE: {clean_n}/{len(results)} clean | {len(results)-clean_n} flagged | {counts} -> {audit_out}", flush=True)
    return payload


AUDIT_SKIP_KEYS = {
    "jacques brel||amsterdam",          # canonical live-only recording (1964/65)
    "patrick bruel||qui a le droit",    # canonical live debut single (1991 Si ce soir)
    "zaho de sagazan||dis moi que tu m aimes",  # quiet piano ballad triggers <8kHz acoustically
}


def fix_audited_mp3s(
    audit_path: Path,
    out_root: Path,
    overrides_path: Path | None = None,
    workers: int = 4,
    migrate_clips: bool = False,
) -> dict[str, Any]:
    """Re-download flagged MP3s from data/audio_audit.json using all guardrails and swap only when clean/better."""
    audit = json.loads(audit_path.read_text(encoding="utf-8"))
    audio_ov = load_audio_overrides(overrides_path)
    targets = []
    for it in audit.get("items", []):
        if it.get("key") in AUDIT_SKIP_KEYS:
            continue
        iss = it.get("issues") or []
        only_clip = all(x == "music_video_clip" for x in iss)
        if only_clip and not migrate_clips:
            continue
        # Skip harmless Best-Of album tags when duration already matches studio within ±5s and no other issue exists
        only_bestof_tag = all(x.startswith("banned_id3_album:") for x in iss)
        if only_bestof_tag and it.get("expected_duration") and abs(float(it.get("actual_duration") or 0) - float(it["expected_duration"])) <= 5.0:
            continue
        # Skip mild dur_warn-only (15..25s) fade-out diffs unless combined with clip/banned tag
        if all(x.startswith("dur_warn:") for x in iss):
            continue
        targets.append(it)
    print(f"[fix-audited] Upgrading {len(targets)} flagged MP3s (migrate_clips={migrate_clips}, workers={workers})...", flush=True)

    def _fix_one(it: dict[str, Any]) -> dict[str, Any]:
        old_p = out_root / it["rel"]
        old_id = it.get("yt_id") or ""
        k1 = f"{norm(it['artist'])}||{norm(it['title'])}"
        k2 = f"{norm(it['artist'])}||{norm(strip_parens(it['title']))}"
        forced = audio_ov.get(k1) or audio_ov.get(k2)
        cands = resolve_candidates(
            it["artist"], it["title"],
            orig_year=it.get("year"),
            original_album=it.get("original_album") or None,
            expected_duration=it.get("expected_duration"),
            exclude_ids={old_id} if old_id and not forced else None,
            max_verified=3,
            forced_vid=forced,
        )
        # Never migrate a clip or duration-mismatched track to another music video clip!
        cands = [c for c in cands if not c.get("is_mv")]
        if not cands:
            return {"key": it["key"], "rel": it["rel"], "issues": it["issues"], "status": "no_audio_only_cand"}

        # For pure dur_severe fixes, require the new candidate to be strictly closer to expected_duration
        exp_d = it.get("expected_duration")
        act_d = float(it.get("actual_duration") or 0)
        if exp_d and all(x.startswith("dur_severe:") for x in it["issues"]):
            old_err = abs(act_d - float(exp_d))
            cands = [c for c in cands if c.get("duration") and abs(float(c["duration"]) - float(exp_d)) < min(old_err - 10.0, 18.0)]
            if not cands:
                return {"key": it["key"], "rel": it["rel"], "issues": it["issues"], "status": "no_closer_duration_cand"}

        cand_root = dict(cands[0])
        cand_root["fallbacks"] = cands[1:]
        with tempfile.TemporaryDirectory(prefix="fix_aud_") as td:
            tmp_root = Path(td)
            stem, ok, msg = download_with_guardrails(cand_root, tmp_root, orig_year=it.get("year"))
            if not ok:
                return {"key": it["key"], "rel": it["rel"], "issues": it["issues"], "status": f"dl_failed:{msg}"}
            new_mp3 = tmp_root / cand_root["slug"] / f"{stem}.mp3"
            if not new_mp3.exists():
                return {"key": it["key"], "rel": it["rel"], "issues": it["issues"], "status": "missing_tmp"}
            if any(x.startswith("spectral:") for x in it["issues"]) and "ok_warn:spectral:" in msg:
                new_hf, new_vhf, _ = spectral_metrics(new_mp3)
                if (new_hf + new_vhf) <= (float(it.get("hf_db", -99)) + float(it.get("vhf_db", -99)) + 2.0):
                    return {"key": it["key"], "rel": it["rel"], "issues": it["issues"], "status": "kept_old_not_cleaner"}
            dst_dir = out_root / it["slug"]
            dst_dir.mkdir(parents=True, exist_ok=True)
            dst_mp3 = dst_dir / new_mp3.name
            shutil.move(str(new_mp3), str(dst_mp3))
            if old_p.exists() and old_p.resolve() != dst_mp3.resolve():
                old_p.unlink()
            return {
                "key": it["key"], "rel": it["rel"], "new_rel": f"{it['slug']}/{dst_mp3.name}",
                "old_id": old_id, "new_id": cand_root["id"], "new_reason": cand_root.get("reason"),
                "issues": it["issues"], "status": "replaced",
            }

    stats: dict[str, int] = {"replaced": 0, "skipped_or_failed": 0}
    details: list[dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
        for i, rec in enumerate(ex.map(_fix_one, targets), 1):
            details.append(rec)
            st = rec["status"]
            if st == "replaced":
                stats["replaced"] += 1
            else:
                stats["skipped_or_failed"] += 1
            if i % 10 == 0 or i == len(targets):
                print(f"  [fix-audited] {i}/{len(targets)} | replaced={stats['replaced']} | {st} | {rec['rel']}", flush=True)
    report_path = audit_path.parent / "audio_fix_report.json"
    tmp_r = report_path.with_suffix(".json.tmp")
    tmp_r.write_text(json.dumps({"stats": stats, "total": len(targets), "details": details}, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp_r, report_path)
    print(f"[fix-audited] DONE: {stats} -> {report_path}", flush=True)
    return stats


def self_test() -> None:
    # Flat-search regressions
    assert score_candidate(
        {"id": "RKn_nKoiR7o", "title": "Rouge (Intrumental)", "channel": "Carole Fredericks - Topic", "duration": 274},
        "Jean-Jacques Goldman", "Rouge",
    ) is None
    assert score_candidate(
        {"id": "LzDbN3V3J8c", "title": "A l'international (Speed Up Version)", "channel": "TAL - Topic", "duration": 180},
        "Tal", "À l'international",
    ) is None
    assert score_candidate(
        {"id": "zO_q3kLdNCs", "title": 'Michel Berger "La groupie du pianiste" | Archive INA', "channel": "Ina Chansons", "duration": 271},
        "Michel Berger", "La groupie du pianiste",
    ) is None

    # Duration lock guardrail: ±12s gets boost, >35s mismatch gets rejected!
    s_exact = score_candidate(
        {"id": "dur11111111", "title": "Sarbacane", "channel": "Francis Cabrel - Topic", "duration": 246, "view_count": 100000},
        "Francis Cabrel", "Sarbacane", expected_duration=248,
    )
    s_long = score_candidate(
        {"id": "dur22222222", "title": "Sarbacane", "channel": "Francis Cabrel - Topic", "duration": 330, "view_count": 100000},
        "Francis Cabrel", "Sarbacane", expected_duration=248,
    )
    assert s_exact is not None and "dur-lock" in s_exact[1], s_exact
    assert s_long is None, "Duration >35s mismatch must be rejected"

    # Full-metadata original-master + duration delta regressions
    assert not verify_full_metadata(
        {"title": "Sarbacane", "album": "Sarbacane", "artist": "Francis Cabrel", "duration": 310, "description": "Provided to YouTube\nSarbacane\n℗ 1989"},
        "Francis Cabrel", "Sarbacane", orig_year=1989, expected_duration=248,
    )[0]
    assert not verify_full_metadata(
        {"title": "Sarbacane", "album": "Autour du blues (Live)", "artist": "Francis Cabrel, Jean-Jacques Goldman", "duration": 240, "description": "Provided to YouTube\nSarbacane\nAutour du blues (Live)\n℗ 2001"},
        "Francis Cabrel", "Sarbacane", orig_year=1989,
    )[0]
    assert not verify_full_metadata(
        {"title": "Eve lève-toi", "album": "Tubes 80 : Tous les hits des années 80", "artist": "Julie Pietri", "duration": 240, "description": "Provided to YouTube by Wagram\nEve lève-toi · Julie Pietri\nTubes 80 : Tous les hits des années 80\n℗ Wagram Music\nReleased on: 2025-03-25"},
        "Julie Pietri", "Ève lève-toi", orig_year=1986,
    )[0]
    assert not verify_full_metadata(
        {"title": "Foule sentimentale", "album": "Studio Saint-Germain (avec Ours & Pierre Souchon)", "artist": "Alain Souchon", "duration": 250, "description": "Provided to YouTube by Parlophone\nFoule sentimentale\nStudio Saint-Germain\n℗ 2025 Warner Music France"},
        "Alain Souchon", "Foule sentimentale", orig_year=1993,
    )[0]
    assert not verify_full_metadata(
        {"title": "L'homme pressé", "album": "Demos - Vol 2", "artist": "Noir Désir", "duration": 220, "description": "Provided to YouTube\nL'homme pressé\nDemos - Vol 2\n℗ 2020 Barclay"},
        "Noir Désir", "L'Homme pressé", orig_year=1996,
    )[0]
    assert not verify_full_metadata(
        {"title": "Vous Les Copains", "album": "Soirée Dansante Vol. 2", "artist": "Génératon Twist", "duration": 150, "description": "Provided to YouTube\nVous Les Copains · Génératon Twist"},
        "Sheila", "Vous les copains, je ne vous oublierai jamais", orig_year=1964,
    )[0]

    # Genuine original studio master on a reissue/Best-Of with original ℗ year MUST pass
    assert verify_full_metadata(
        {"title": "Sarbacane", "album": "L'essentiel / 1977 - 2007", "artist": "Francis Cabrel", "duration": 246, "description": "Provided to YouTube by Sony\nSarbacane · Francis Cabrel\nL'essentiel / 1977 - 2007\n℗ 1989 Chandelle Productions"},
        "Francis Cabrel", "Sarbacane", orig_year=1989, expected_duration=248,
    )[0]
    # Pure Audio / Topic must ALWAYS beat Clip officiel even with far fewer views
    s_audio = score_candidate(
        {"id": "aaa11111111", "title": "On veut des légendes (Audio officiel)", "channel": "Eddy Mitchell", "duration": 269, "view_count": 5000},
        "Eddy Mitchell", "On veut des légendes",
    )
    s_clip = score_candidate(
        {"id": "bbb22222222", "title": "Eddy Mitchell - On veut des légendes (Clip officiel)", "channel": "Eddy Mitchell", "duration": 265, "view_count": 50000000},
        "Eddy Mitchell", "On veut des légendes",
    )
    assert s_audio is not None and s_clip is not None and s_audio[0] > s_clip[0] + 50, (s_audio, s_clip)

    # AcoustID graceful skip when no API key is configured
    saved_key = os.environ.pop("ACOUSTID_API_KEY", None)
    try:
        assert verify_acoustid(Path("nonexistent.mp3"), "Goldman", "Envole-moi")[0] == "skipped"
    finally:
        if saved_key is not None:
            os.environ["ACOUSTID_API_KEY"] = saved_key

    # catalog_master.json task loading ignores archived tracks and keeps active studio metadata
    with tempfile.TemporaryDirectory() as td:
        mpath = Path(td) / "catalog_master.json"
        mpath.write_text(json.dumps({
            "tracks": [
                {"artist": "Céline Dion", "title": "Le ballet", "status": "active", "year": 1995, "original_album": "D'eux", "duration_sec": 265},
                {"artist": "Tim Dup", "title": "Soleil noir", "status": "archived", "year": 2018},
            ]
        }), encoding="utf-8")
        tasks, sk = load_tasks(mpath, Path(td) / "inputs")
        assert len(tasks) == 1 and sk == 0 and tasks[0]["original_album"] == "D'eux" and tasks[0]["duration_sec"] == 265

    print("self-test passed (duration lock + full original-master + audio-over-clip + catalog_master + AcoustID fallback verified)")


def main() -> None:
    load_dotenv(Path(__file__).resolve().parent / ".env")
    p = argparse.ArgumentParser()
    p.add_argument("input_json", type=Path, nargs="?", help="data/catalog_master.json ou input.json")
    p.add_argument("out_root", type=Path, nargs="?", help="Dossier de sortie inputs/")
    p.add_argument("--cache", type=Path, default=None)
    p.add_argument("--year-cache", type=Path, default=None)
    p.add_argument("--overrides", type=Path, default=Path("data/overrides.json"))
    p.add_argument("--audit-out", type=Path, default=Path("data/audio_audit.json"))
    p.add_argument("--resolve-workers", type=int, default=4)
    p.add_argument("--workers", type=int, default=4)
    p.add_argument("--resolve-only", action="store_true")
    p.add_argument("--include-proposed", action="store_true", help="Télécharger aussi proposed_additions de catalog_master.json")
    p.add_argument("--audit-existing", action="store_true", help="Auditer tous les MP3 actifs dans inputs/ vs catalog_master.json")
    p.add_argument("--check-yt-clips", action="store_true", help="Vérifier en ligne sur YouTube si chaque MP3 non-Topic est un clip")
    p.add_argument("--fix-audited", action="store_true", help="Retélécharger les MP3 signalés dans data/audio_audit.json")
    p.add_argument("--migrate-clips", action="store_true", help="Migrer aussi les clips musicaux vers des versions Topic audio-only")
    p.add_argument("--self-test", action="store_true")
    args = p.parse_args()

    if args.self_test:
        self_test()
        return

    if args.audit_existing:
        if not args.input_json or not args.out_root:
            p.error("--audit-existing requires catalog_master.json and out_root")
        audit_existing_mp3s(args.input_json, args.out_root, args.audit_out, workers=args.workers, check_yt_clips=args.check_yt_clips)
        if args.fix_audited:
            fix_audited_mp3s(args.audit_out, args.out_root, overrides_path=args.overrides, workers=args.workers, migrate_clips=args.migrate_clips)
        return

    if args.fix_audited:
        if not args.out_root:
            p.error("--fix-audited requires out_root (e.g. inputs)")
        fix_audited_mp3s(args.audit_out, args.out_root, overrides_path=args.overrides, workers=args.workers, migrate_clips=args.migrate_clips)
        return

    if not args.input_json or not args.out_root:
        p.error("input_json and out_root are required unless --self-test is set")

    yc_path = args.year_cache or (Path(__file__).resolve().parent / ".models" / "year_cache.json")
    year_map = load_year_cache(yc_path)
    audio_ov = load_audio_overrides(args.overrides)

    cache_path = args.cache or (Path(__file__).resolve().parent / ".download_cache.json")
    cache: dict[str, dict[str, Any]] = {}
    if cache_path.exists():
        cache = json.loads(cache_path.read_text(encoding="utf-8"))

    todo, already_have = load_tasks(args.input_json, args.out_root, include_proposed=args.include_proposed)
    print(f"Tracks already in {args.out_root}: {already_have} | Remaining to process: {len(todo)}", flush=True)
    if not todo:
        return

    to_resolve = [
        t for t in todo
        if f"{slugify(t['artist'])}|{norm(t['title'])}" not in cache
        or not cache[f"{slugify(t['artist'])}|{norm(t['title'])}"].get("id")
    ]
    if to_resolve:
        print(f"Resolving {len(to_resolve)} tracks ({args.resolve_workers} threads, 4+1 studio guardrails)...", flush=True)
        with concurrent.futures.ThreadPoolExecutor(max_workers=args.resolve_workers) as ex:
            fut_map = {}
            for t in to_resolve:
                a, ti = t["artist"], t["title"]
                yr = t.get("year") or year_map.get((norm(a), norm(strip_parens(ti))))
                forced = audio_ov.get(f"{norm(a)}||{norm(ti)}") or audio_ov.get(f"{norm(a)}||{norm(strip_parens(ti))}")
                fut = ex.submit(
                    resolve_track, a, ti, yr, True,
                    t.get("original_album") or None, t.get("duration_sec"), forced,
                )
                fut_map[fut] = t
            for i, fut in enumerate(concurrent.futures.as_completed(fut_map), 1):
                res = fut.result()
                cache[f"{res['slug']}|{norm(res['title'])}"] = res
                if i % 25 == 0 or i == len(to_resolve):
                    cache_path.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")
                    print(f"  Resolved {i}/{len(to_resolve)}", flush=True)

    resolved_items = [cache[f"{slugify(t['artist'])}|{norm(t['title'])}"] for t in todo]
    meta_by_key = {f"{slugify(t['artist'])}|{norm(t['title'])}": t for t in todo}
    missing = [x for x in resolved_items if not x.get("id")]
    print(f"Resolution summary: {len(resolved_items) - len(missing)}/{len(resolved_items)} found | {len(missing)} missing", flush=True)
    for m in missing[:25]:
        print(f"  MISSING: {m['artist']} - {m['title']}", flush=True)
    if args.resolve_only:
        return

    _, existing_ids = scan_existing_mp3s(args.out_root)
    dl_items = [x for x in resolved_items if x.get("id") and x["id"] not in existing_ids]
    print(f"Downloading {len(dl_items)} MP3s ({args.workers} workers, spectral + optional AcoustID auto-fallback)...", flush=True)

    ok_count = 0
    fails: list[tuple[str, str]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as ex:
        futs = []
        for it in dl_items:
            mt = meta_by_key.get(f"{it['slug']}|{norm(it['title'])}") or {}
            futs.append(ex.submit(download_with_guardrails, it, args.out_root, mt.get("year"), mt.get("mbid") or None))
        for i, fut in enumerate(concurrent.futures.as_completed(futs), 1):
            stem, ok, msg = fut.result()
            if ok:
                ok_count += 1
            else:
                fails.append((stem, msg))
            if i % 20 == 0 or not ok or i == len(dl_items):
                status = "OK" if ok else f"FAIL: {msg}"
                print(f"  [{i:4d}/{len(dl_items)}] {status} | {stem} ({msg})", flush=True)

    print(f"\nDownload finished: {ok_count}/{len(dl_items)} ok, {len(fails)} failed, {len(missing)} unresolved.", flush=True)
    if fails:
        fail_path = cache_path.with_suffix(".failed.json")
        fail_path.write_text(json.dumps(fails, ensure_ascii=False, indent=2), encoding="utf-8")
        sys.exit(1)


if __name__ == "__main__":
    main()
