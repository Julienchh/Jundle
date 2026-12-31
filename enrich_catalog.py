#!/usr/bin/env python3
"""Enrich catalog.json with zero-spoiler popularity clues (no GPU required).

Adds three complementary, epoch-fair French music clues per track:
  1. Decade-calibrated notoriety via Deezer FR (`popularity_tier`, `popularity_pct`, `deezer_rank`)
  2. Track rank inside the artist's Deezer discography (`artist_rank_tier`, `artist_rank_pos`)
  3. Official French SNEP Single certification (`snep_cert`: Diamant / Platine / Or / Argent)

All external API responses are cached atomically in `.models/popularity_cache.json`.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import os
import re
import threading
import time
import unicodedata
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) bandle-fr/1.0"
FEAT_SPLIT_RE = re.compile(r"\s+(?:feat\.?|ft\.?|featuring|avec|with|&|et|x|,|/|，)\s+", re.I)
PAREN_RE = re.compile(r"\s*[\(\[].*?[\)\]]")
TITLE_SEP_RE = re.compile(r"^(.+?)\s+[-–—|]\s+(.+)$")
CHANNEL_SUFFIX_RE = re.compile(r"\s+(?:officiel(?:le)?|official|vevo|topic|music|cha[îi]ne\s+officielle)$", re.I)

CERT_RANK = {
    "Diamant": 4,
    "Platine": 3,
    "Or": 2,
    "Argent": 1,
}


def norm_text(s: str) -> str:
    s = unicodedata.normalize("NFD", s or "")
    s = "".join(c for c in s if unicodedata.category(c) != "Mn").lower()
    s = re.sub(r"['’`]", " ", s)
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def clean_title_for_search(title: str) -> str:
    base = PAREN_RE.sub("", title or "").strip()
    return base or (title or "").strip()


def primary_artist(artist: str) -> str:
    parts = [p.strip() for p in FEAT_SPLIT_RE.split(artist or "") if p.strip()]
    return parts[0] if parts else (artist or "").strip()


def clean_artist_and_title(artist: str, title: str) -> tuple[str, str]:
    """Strip YouTube 'Artist - Title' prefixes and channel suffixes for clean Deezer/SNEP lookup."""
    pa = CHANNEL_SUFFIX_RE.sub("", primary_artist(artist)).strip() or primary_artist(artist)
    ct = clean_title_for_search(title)
    m = TITLE_SEP_RE.match(ct)
    if m:
        pref, rest = m.group(1).strip(), m.group(2).strip()
        if len(rest) >= 2:
            p_toks = _tokens(pref)
            a_toks = _tokens(artist)
            if p_toks and (artists_overlap(artist, pref) or p_toks.issubset(a_toks)):
                ct = rest
                # When YouTube channel adds extra suffix ("Boulevard des Airs BDA"), title prefix is cleaner!
                if len(pref) < len(pa) and p_toks.issubset(_tokens(pa)):
                    pa = pref
    return pa, ct


def normalize_snep_cert(raw: str) -> str | None:
    low = norm_text(raw)
    if not low:
        return None
    if "diamant" in low:
        return "Diamant"
    if "platine" in low:
        return "Platine"
    if "or" in low.split():
        return "Or"
    if "argent" in low:
        return "Argent"
    return None


def _tokens(s: str) -> set[str]:
    toks = [w for w in norm_text(s).split() if len(w) >= 2 or w.isdigit()]
    return set(toks) if toks else set(norm_text(s).split())


def titles_match(target_title: str, cand_title: str) -> bool:
    nt = norm_text(clean_title_for_search(target_title))
    nc = norm_text(clean_title_for_search(cand_title))
    if not nt or not nc:
        return False
    if nt == nc:
        return True
    if len(nt) >= 5 and (nt in nc or nc in nt):
        return True
    tt, ct = _tokens(nt), _tokens(nc)
    if not tt or not ct:
        return False
    inter = len(tt & ct)
    return (inter / len(tt) >= 0.80) and (inter / len(ct) >= 0.65)


def artists_overlap(target_artist: str, cand_artist: str) -> bool:
    na = norm_text(primary_artist(target_artist))
    nc = norm_text(cand_artist)
    if not na or not nc:
        return False
    if na == nc or na in nc or nc in na:
        return True
    ta, tc = _tokens(na), _tokens(nc)
    if not ta or not tc:
        return False
    return (len(ta & tc) / min(len(ta), len(tc))) >= 0.66


def _http_get(url: str, timeout: float = 12.0, retries: int = 2) -> bytes | None:
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except Exception:
            if attempt < retries:
                time.sleep(0.6 * (attempt + 1))
    return None


_DEEZER_LOCK = threading.Lock()
_DEEZER_NEXT_TS = 0.0


def _deezer_get_json(url: str) -> dict[str, Any] | None:
    """Strictly rate-limited Deezer JSON getter (<= 7 req/s, well under Deezer's 50 req/5s quota)."""
    global _DEEZER_NEXT_TS
    for attempt in range(4):
        with _DEEZER_LOCK:
            now = time.monotonic()
            wait = _DEEZER_NEXT_TS - now
            if wait > 0:
                time.sleep(wait)
            _DEEZER_NEXT_TS = time.monotonic() + 0.14
        raw = _http_get(url, timeout=10.0, retries=1)
        if not raw:
            time.sleep(0.8 * (attempt + 1))
            continue
        try:
            payload = json.loads(raw.decode("utf-8"))
        except Exception:
            continue
        if payload.get("error"):
            # Quota burst -> back off cleanly before retrying
            time.sleep(2.0 * (attempt + 1))
            continue
        return payload
    return None


def fetch_deezer_track(artist: str, title: str) -> dict[str, Any] | None:
    """Query Deezer FR Search API (no key) and return highest-ranked matching release (None on network error)."""
    pa, ct = clean_artist_and_title(artist, title)
    queries = [
        f'artist:"{pa}" track:"{ct}"',
        f"{pa} {ct}",
    ]
    best: dict[str, Any] | None = None
    any_ok = False
    for q in queries:
        url = "https://api.deezer.com/search?" + urllib.parse.urlencode({"q": q, "limit": 12})
        payload = _deezer_get_json(url)
        if payload is None:
            continue
        any_ok = True
        for item in payload.get("data", []):
            cand_artist = (item.get("artist") or {}).get("name", "")
            cand_title = item.get("title", "")
            if not (artists_overlap(pa, cand_artist) or artists_overlap(artist, cand_artist)):
                continue
            if not titles_match(ct, cand_title):
                continue
            rank = int(item.get("rank") or 0)
            if best is None or rank > best["rank"]:
                best = {
                    "track_id": int(item.get("id") or 0),
                    "artist_id": int((item.get("artist") or {}).get("id") or 0),
                    "rank": rank,
                    "matched_title": cand_title,
                    "matched_artist": cand_artist,
                }
        if best is not None:
            break
    if not any_ok:
        return None
    return best or {}


def fetch_deezer_artist_top(artist_id: int) -> list[dict[str, Any]] | None:
    """Fetch top 50 tracks for a Deezer artist ID, deduplicated by clean title (None on network error)."""
    if not artist_id:
        return []
    url = f"https://api.deezer.com/artist/{artist_id}/top?limit=50"
    payload = _deezer_get_json(url)
    if payload is None:
        return None

    dedup: list[dict[str, Any]] = []
    seen_titles: list[str] = []
    for item in payload.get("data", []):
        ct = clean_title_for_search(item.get("title", ""))
        if any(titles_match(ct, prev) for prev in seen_titles):
            continue
        seen_titles.append(ct)
        dedup.append({
            "id": int(item.get("id") or 0),
            "title": item.get("title", ""),
            "rank": int(item.get("rank") or 0),
        })
    return dedup


def match_artist_top(track_title: str, deezer_track_id: int, top_list: list[dict[str, Any]]) -> tuple[int | None, str | None]:
    """Return (1-indexed rank position, tier key) inside the artist's deduplicated Deezer Top 50."""
    if not top_list:
        return None, None
    pos: int | None = None
    for idx, item in enumerate(top_list, start=1):
        if (deezer_track_id and item.get("id") == deezer_track_id) or titles_match(track_title, item.get("title", "")):
            pos = idx
            break
    if pos is not None:
        if pos == 1:
            return 1, "top1"
        if pos <= 3:
            return pos, "top3"
        if pos <= 10:
            return pos, "top10"
        return pos, "deep"
    # Not found in top 50 (only classify as "deep" if artist has a real catalog >= 8 tracks)
    return None, ("deep" if len(top_list) >= 8 else None)


def _fetch_snep_csv_rows(params: dict[str, str]) -> list[dict[str, str]] | None:
    """Query snepmusique.com/les-certifications/ and parse its official CSV export (None on network error)."""
    url = "https://snepmusique.com/les-certifications/?" + urllib.parse.urlencode(params)
    html_bytes = _http_get(url, timeout=15.0)
    if html_bytes is None:
        return None
    html = html_bytes.decode("utf-8", "ignore")
    m = re.search(r'https://snepmusique\.com/wp-content/uploads/[^"\']+\.csv', html, re.I)
    if not m:
        return []
    csv_bytes = _http_get(m.group(0), timeout=15.0)
    if csv_bytes is None:
        return None
    text = csv_bytes.decode("utf-8-sig", "ignore")
    rows: list[dict[str, str]] = []
    reader = csv.DictReader(io.StringIO(text), delimiter=";")
    for row in reader:
        clean_row = {(k or "").strip(): (v or "").strip() for k, v in row.items()}
        if clean_row:
            rows.append(clean_row)
    return rows


def fetch_snep_artist_singles(artist: str) -> dict[str, Any] | None:
    """Fetch official SNEP Single certifications for one primary artist (normalizing hyphens)."""
    pa = primary_artist(artist)
    # SNEP database strips hyphens (e.g. "JEAN JACQUES GOLDMAN" not "JEAN-JACQUES GOLDMAN")
    q_artist = re.sub(r"[-–—]+", " ", pa).strip()
    rows = _fetch_snep_csv_rows({"interprete": q_artist, "categorie": "Singles"})
    if rows is None:
        return None
    certs: list[dict[str, str]] = []
    for r in rows:
        cert = normalize_snep_cert(r.get("Certification", ""))
        if not cert:
            continue
        certs.append({
            "artist": r.get("Interprete", ""),
            "title": r.get("Titre", ""),
            "cert": cert,
            "date": r.get("Date de constat", ""),
        })
    return {"truncated": len(rows) >= 30, "certs": certs}


def fetch_snep_single_exact(artist: str, title: str) -> tuple[bool, str | None]:
    """Fallback title-filtered SNEP lookup for prolific artists whose artist CSV hit the 30-row cap."""
    pa = re.sub(r"[-–—]+", " ", primary_artist(artist)).strip()
    ct = clean_title_for_search(title)
    rows = _fetch_snep_csv_rows({"interprete": pa, "titre": ct, "categorie": "Singles"})
    if rows is None:
        return False, None
    best: str | None = None
    for r in rows:
        if not titles_match(title, r.get("Titre", "")):
            continue
        cert = normalize_snep_cert(r.get("Certification", ""))
        if cert and (best is None or CERT_RANK[cert] > CERT_RANK[best]):
            best = cert
    return True, best


def best_snep_cert_from_list(title: str, certs: list[dict[str, str]]) -> str | None:
    best: str | None = None
    for c in certs:
        if titles_match(title, c.get("title", "")):
            cert = c.get("cert")
            if cert in CERT_RANK and (best is None or CERT_RANK[cert] > CERT_RANK[best]):
                best = cert
    return best


def _decade_bucket(year: int | None) -> str:
    if not year:
        return "unknown"
    dec = (int(year) // 10) * 10
    if dec < 1970:
        return "pre1970s"
    return f"{dec}s"


def compute_decade_tiers(tracks: list[dict[str, Any]]) -> None:
    """Assign epoch-fair `popularity_tier` & `popularity_pct` (0..100) in-place from `deezer_rank`."""
    buckets: dict[str, list[dict[str, Any]]] = {}
    all_ranked: list[int] = []
    for t in tracks:
        rk = t.get("deezer_rank")
        if isinstance(rk, int) and rk > 0:
            all_ranked.append(rk)
            b = _decade_bucket(t.get("year"))
            buckets.setdefault(b, []).append(t)

    all_ranked.sort()

    for b, items in buckets.items():
        # Use global distribution if a decade bucket has too few tracks (< 15)
        ref_ranks = sorted(int(x["deezer_rank"]) for x in items) if (b != "unknown" and len(items) >= 15) else all_ranked
        n_ref = len(ref_ranks)
        if n_ref == 0:
            continue
        for t in items:
            rk = int(t["deezer_rank"])
            # Percentile rank (0..100): fraction of bucket tracks with rank <= rk
            below = sum(1 for v in ref_ranks if v < rk)
            equal = sum(1 for v in ref_ranks if v == rk)
            pct = int(round(100.0 * (below + 0.5 * equal) / n_ref))
            pct = max(1, min(100, pct))
            t["popularity_pct"] = pct

            if pct >= 80:
                tier = "culte"
            elif pct >= 50:
                tier = "hit"
            elif pct >= 20:
                tier = "connu"
            else:
                tier = "pepite"

            # Official SNEP Diamant single can never be labeled an obscure "pepite"
            if t.get("snep_cert") == "Diamant" and tier in ("pepite", "connu"):
                tier = "hit"
            t["popularity_tier"] = tier


def _load_cache(path: Path) -> dict[str, Any]:
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("deezer_tracks", {})
                data.setdefault("deezer_artists", {})
                data.setdefault("snep_artists", {})
                data.setdefault("snep_exact", {})
                return data
        except Exception:
            pass
    return {"deezer_tracks": {}, "deezer_artists": {}, "snep_artists": {}, "snep_exact": {}}


def _save_cache(path: Path, cache: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def enrich_catalog(
    data_dir: Path,
    cache_path: Path,
    skip_snep: bool = False,
    workers: int = 4,
    sync_meta: bool = True,
) -> dict[str, Any]:
    """Enrich catalog.json (+ each track's meta.json) with Deezer & SNEP clues."""
    cat_path = data_dir / "catalog.json"
    cat = json.loads(cat_path.read_text(encoding="utf-8"))
    tracks: list[dict[str, Any]] = cat.get("tracks", [])
    cache = _load_cache(cache_path)
    lock = threading.Lock()

    t0 = time.perf_counter()

    # Stage 1: Deezer track search (rank + artist_id)
    dz_todo = []
    for t in tracks:
        ca, ct = clean_artist_and_title(t["artist"], t["title"])
        k = f"{norm_text(ca)}||{norm_text(ct)}"
        if k not in cache["deezer_tracks"]:
            dz_todo.append((k, ca, ct))
    # Deduplicate keys
    dz_todo = list({x[0]: x for x in dz_todo}.values())
    print(f"[enrich] Stage 1/3 Deezer tracks: {len(dz_todo)} to fetch ({len(tracks) - len(dz_todo)} cached)", flush=True)

    if dz_todo:
        done_n = 0

        def _work_dz(item: tuple[str, str, str]) -> tuple[str, dict[str, Any] | None]:
            k, a, ti = item
            return k, fetch_deezer_track(a, ti)

        with ThreadPoolExecutor(max_workers=min(3, workers)) as ex:
            futs = [ex.submit(_work_dz, it) for it in dz_todo]
            for fut in as_completed(futs):
                k, res = fut.result()
                with lock:
                    if res is not None:
                        cache["deezer_tracks"][k] = res
                    done_n += 1
                    if done_n % 100 == 0:
                        _save_cache(cache_path, cache)
                        print(f"  [deezer-tracks] {done_n}/{len(dz_todo)} ({time.perf_counter()-t0:.0f}s)", flush=True)
        _save_cache(cache_path, cache)

    # Stage 2: Deezer artist top tracks (for artist_rank_tier)
    artist_ids = sorted({
        int(v["artist_id"])
        for v in cache["deezer_tracks"].values()
        if isinstance(v, dict) and v.get("artist_id")
    })
    art_todo = [aid for aid in artist_ids if str(aid) not in cache["deezer_artists"]]
    print(f"[enrich] Stage 2/3 Deezer artist tops: {len(art_todo)} to fetch ({len(artist_ids) - len(art_todo)} cached)", flush=True)

    if art_todo:
        done_a = 0

        def _work_art(aid: int) -> tuple[str, list[dict[str, Any]] | None]:
            return str(aid), fetch_deezer_artist_top(aid)

        with ThreadPoolExecutor(max_workers=min(3, workers)) as ex:
            for fut in as_completed([ex.submit(_work_art, aid) for aid in art_todo]):
                ak, res = fut.result()
                with lock:
                    if res is not None:
                        cache["deezer_artists"][ak] = res
                    done_a += 1
                    if done_a % 80 == 0:
                        _save_cache(cache_path, cache)
                        print(f"  [deezer-artists] {done_a}/{len(art_todo)} ({time.perf_counter()-t0:.0f}s)", flush=True)
        _save_cache(cache_path, cache)

    # Stage 3: Official SNEP Single certifications (per clean/Deezer artist, fallback per-title if truncated at 30)
    if not skip_snep:
        pa_map: dict[str, str] = {}
        for t in tracks:
            ca, ct = clean_artist_and_title(t["artist"], t["title"])
            tk = f"{norm_text(ca)}||{norm_text(ct)}"
            dz_art = (cache["deezer_tracks"].get(tk) or {}).get("matched_artist")
            # Prefer canonical Deezer artist name when available (cleans up YouTube channel suffixes!)
            best_a = dz_art if dz_art else ca
            pk = norm_text(best_a)
            if pk and pk not in pa_map:
                pa_map[pk] = best_a

        snep_todo = [(pk, pa) for pk, pa in pa_map.items() if pk not in cache["snep_artists"]]
        print(f"[enrich] Stage 3/3 SNEP artists: {len(snep_todo)} to fetch ({len(pa_map) - len(snep_todo)} cached)", flush=True)

        if snep_todo:
            done_s = 0

            def _work_snep(item: tuple[str, str]) -> tuple[str, dict[str, Any] | None]:
                pk, pa = item
                time.sleep(0.18)
                return pk, fetch_snep_artist_singles(pa)

            with ThreadPoolExecutor(max_workers=min(3, workers)) as ex:
                for fut in as_completed([ex.submit(_work_snep, it) for it in snep_todo]):
                    pk, res = fut.result()
                    with lock:
                        if res is not None:
                            cache["snep_artists"][pk] = res
                        done_s += 1
                        if done_s % 60 == 0:
                            _save_cache(cache_path, cache)
                            print(f"  [snep-artists] {done_s}/{len(snep_todo)} ({time.perf_counter()-t0:.0f}s)", flush=True)
            _save_cache(cache_path, cache)

        # Exact title fallback ONLY for tracks of prolific artists whose artist CSV hit the 30-row cap
        exact_todo = []
        for t in tracks:
            ca, ct = clean_artist_and_title(t["artist"], t["title"])
            tk = f"{norm_text(ca)}||{norm_text(ct)}"
            dz_art = (cache["deezer_tracks"].get(tk) or {}).get("matched_artist")
            best_a = dz_art if dz_art else ca
            pk = norm_text(best_a)
            s_entry = cache["snep_artists"].get(pk, {})
            if s_entry.get("truncated"):
                found_fast = best_snep_cert_from_list(ct, s_entry.get("certs", []))
                if not found_fast:
                    ek = f"{pk}||{norm_text(ct)}"
                    if ek not in cache["snep_exact"]:
                        exact_todo.append((ek, best_a, ct))
        exact_todo = list({x[0]: x for x in exact_todo}.values())
        if exact_todo:
            print(f"[enrich] SNEP truncated-artist exact lookups: {len(exact_todo)}", flush=True)

            def _work_exact(item: tuple[str, str, str]) -> tuple[str, bool, str | None]:
                ek, a, ti = item
                time.sleep(0.18)
                ok, cert = fetch_snep_single_exact(a, ti)
                return ek, ok, cert

            with ThreadPoolExecutor(max_workers=min(3, workers)) as ex:
                for fut in as_completed([ex.submit(_work_exact, it) for it in exact_todo]):
                    ek, ok, cert = fut.result()
                    with lock:
                        if ok:
                            cache["snep_exact"][ek] = cert
            _save_cache(cache_path, cache)

    # Apply all enriched clues to catalog tracks
    dz_matched = 0
    art_matched = 0
    snep_matched = 0

    for t in tracks:
        ca, ct = clean_artist_and_title(t["artist"], t["title"])
        tk = f"{norm_text(ca)}||{norm_text(ct)}"

        dz = cache["deezer_tracks"].get(tk) or {}
        if dz.get("rank"):
            t["deezer_rank"] = int(dz["rank"])
            dz_matched += 1
            aid = str(dz.get("artist_id") or "")
            top_list = cache["deezer_artists"].get(aid, [])
            pos, atier = match_artist_top(ct, int(dz.get("track_id") or 0), top_list)
            if atier:
                t["artist_rank_tier"] = atier
                art_matched += 1
            else:
                t.pop("artist_rank_tier", None)
            if pos is not None:
                t["artist_rank_pos"] = pos
            else:
                t.pop("artist_rank_pos", None)
        else:
            t.pop("deezer_rank", None)
            t.pop("popularity_tier", None)
            t.pop("popularity_pct", None)
            t.pop("artist_rank_tier", None)
            t.pop("artist_rank_pos", None)

        if not skip_snep:
            dz_art = dz.get("matched_artist")
            best_a = dz_art if dz_art else ca
            pk = norm_text(best_a)
            s_entry = cache["snep_artists"].get(pk) or {}
            cert = best_snep_cert_from_list(ct, s_entry.get("certs", []))
            if not cert and s_entry.get("truncated"):
                cert = cache["snep_exact"].get(f"{pk}||{norm_text(ct)}")
            if cert:
                t["snep_cert"] = cert
                snep_matched += 1
            else:
                t.pop("snep_cert", None)

    compute_decade_tiers(tracks)

    # Atomically write updated catalog.json
    tmp_cat = cat_path.with_suffix(".json.tmp")
    tmp_cat.write_text(json.dumps(cat, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp_cat, cat_path)

    # Mirror enriched fields into each track's meta.json so future pipeline cache hits keep them
    if sync_meta:
        clue_keys = ("deezer_rank", "popularity_tier", "popularity_pct", "artist_rank_tier", "artist_rank_pos", "snep_cert")
        for t in tracks:
            mp = data_dir / "tracks" / t["id"] / "meta.json"
            if not mp.exists():
                continue
            try:
                m = json.loads(mp.read_text(encoding="utf-8"))
                entry = m.get("entry")
                if isinstance(entry, dict):
                    for ck in clue_keys:
                        if ck in t:
                            entry[ck] = t[ck]
                        else:
                            entry.pop(ck, None)
                    tmp_m = mp.with_suffix(".json.tmp")
                    tmp_m.write_text(json.dumps(m, ensure_ascii=False, indent=2), encoding="utf-8")
                    os.replace(tmp_m, mp)
            except Exception:
                pass

    tier_counts: dict[str, int] = {}
    art_counts: dict[str, int] = {}
    snep_counts: dict[str, int] = {}
    for t in tracks:
        if t.get("popularity_tier"):
            tier_counts[t["popularity_tier"]] = tier_counts.get(t["popularity_tier"], 0) + 1
        if t.get("artist_rank_tier"):
            art_counts[t["artist_rank_tier"]] = art_counts.get(t["artist_rank_tier"], 0) + 1
        if t.get("snep_cert"):
            snep_counts[t["snep_cert"]] = snep_counts.get(t["snep_cert"], 0) + 1

    summary = {
        "total": len(tracks),
        "deezer_matched": dz_matched,
        "artist_rank_matched": art_matched,
        "snep_matched": snep_matched,
        "popularity_tiers": tier_counts,
        "artist_rank_tiers": art_counts,
        "snep_certs": snep_counts,
        "elapsed_sec": round(time.perf_counter() - t0, 1),
    }
    print(f"[enrich] DONE in {summary['elapsed_sec']}s: {json.dumps(summary, ensure_ascii=False)}", flush=True)
    return summary


def self_test() -> None:
    """Fast offline unit check for decade normalization, artist top ranking, and SNEP cert parsing."""
    assert normalize_snep_cert("Double Diamant") == "Diamant"
    assert normalize_snep_cert("Triple Platine") == "Platine"
    assert normalize_snep_cert("Or") == "Or"
    assert normalize_snep_cert("Inconnu") is None
    assert clean_artist_and_title("Boulevard des Airs BDA", "Boulevard des Airs - Emmène-moi") == ("Boulevard des Airs", "Emmène-moi")

    # Highest certification wins across duplicate historical rows
    certs = [
        {"title": "Pour que tu m'aimes encore", "cert": "Platine"},
        {"title": "POUR QUE TU M'AIMES ENCORE", "cert": "Diamant"},
    ]
    assert best_snep_cert_from_list("Pour que tu m'aimes encore", certs) == "Diamant"

    # Artist top matching handles remaster suffixes & tier boundaries
    top = [
        {"id": 1, "title": "La groupie du pianiste (Remasterisé 2002)"},
        {"id": 2, "title": "Le paradis blanc"},
        {"id": 3, "title": "Quelques mots d'amour"},
        {"id": 4, "title": "Chanter pour ceux qui sont loin de chez eux"},
    ] + [{"id": i, "title": f"Titre {i}"} for i in range(5, 16)]
    assert match_artist_top("La groupie du pianiste", 0, top) == (1, "top1")
    assert match_artist_top("Quelques mots d'amour", 0, top) == (3, "top3")
    assert match_artist_top("Titre 8", 0, top) == (8, "top10")
    assert match_artist_top("Inconnu Rare", 0, top) == (None, "deep")

    # Decade calibration: 1970s top hit with rank 550k becomes 'culte' even if 2020s median is 800k!
    synth = (
        [{"id": f"70_{i}", "year": 1975, "deezer_rank": 100_000 + i * 25_000} for i in range(20)]
        + [{"id": f"20_{i}", "year": 2023, "deezer_rank": 600_000 + i * 20_000} for i in range(20)]
    )
    compute_decade_tiers(synth)
    by_id = {x["id"]: x for x in synth}
    assert by_id["70_19"]["popularity_tier"] == "culte", f"1970s top hit misclassified: {by_id['70_19']}"
    assert by_id["20_0"]["popularity_tier"] == "pepite", f"2020s bottom track misclassified: {by_id['20_0']}"
    # SNEP Diamant floor: never 'pepite'
    diam = [{"id": f"d_{i}", "year": 2020, "deezer_rank": 100_000 + i * 10_000} for i in range(20)]
    diam[0]["snep_cert"] = "Diamant"
    compute_decade_tiers(diam)
    assert diam[0]["popularity_tier"] == "hit", f"Diamant floor failed: {diam[0]}"
    print("OK — enrich_catalog self-test passed.")


def main() -> int:
    parser = argparse.ArgumentParser(description="Enrich Jundle catalog.json with Deezer + SNEP popularity clues")
    parser.add_argument("--data", type=Path, default=Path("web/data"), help="Dossier web/data contenant catalog.json")
    parser.add_argument("--cache", type=Path, default=Path(".models/popularity_cache.json"), help="Cache JSON persistant")
    parser.add_argument("--skip-snep", action="store_true", help="Ignorer l'étape SNEP")
    parser.add_argument("--workers", type=int, default=4, help="Concurrence réseau (défaut: 4)")
    parser.add_argument("--self-test", action="store_true", help="Exécuter les vérifications unitaires hors-ligne")
    args = parser.parse_args()
    if args.self_test:
        self_test()
        return 0
    enrich_catalog(args.data, args.cache, skip_snep=args.skip_snep, workers=args.workers)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
