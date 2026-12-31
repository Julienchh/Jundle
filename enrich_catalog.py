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
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) bandle-fr/1.0"
WIKI_UA = "JundleApp/1.0 (https://github.com/Julienchh/Jundle; julienchh@users.noreply.github.com)"
FEAT_SPLIT_RE = re.compile(r"\s+(?:feat\.?|ft\.?|featuring|avec|with|&|et|x|,|/|，)\s+", re.I)
PAREN_RE = re.compile(r"\s*[\(\[].*?[\)\]]")
TITLE_SEP_RE = re.compile(r"^(.+?)\s+[-–—|]\s+(.+)$")
CHANNEL_SUFFIX_RE = re.compile(r"\s+(?:officiel(?:le)?|official|vevo|topic|music|cha[îi]ne\s+officielle)$", re.I)
YT_ID_RE = re.compile(r"\s*\[[A-Za-z0-9_-]{8,16}\]\s*$")
AUDIO_EXTS = {".mp3", ".flac", ".wav", ".m4a", ".ogg", ".opus"}
WIKI_SONG_P31 = {"Q7366", "Q134556", "Q105543609", "Q207628", "Q2188189", "Q7302866", "Q55850593", "Q1573906"}
WIKI_ALBUM_P31 = {"Q482994", "Q208569", "Q169930"}
LEAD_YEAR_RE = re.compile(
    r"(?:sorti(?:e|s)?|paru(?:e|s)?|publi[ée](?:e|s)?|enregistr[ée](?:e|s)?|cr[ée][ée](?:e|s)?)"
    r"(?:\s+en\s+single|\s+en\s+45\s+tours|\s+sur\s+[^.,;]{1,40})?"
    r"\s+(?:en\s+|le\s+\d{1,2}(?:er)?\s+[a-zéûôàî]+\s+)(19\d{2}|20\d{2})\b",
    re.I,
)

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


def _http_get(url: str, timeout: float = 12.0, retries: int = 2, user_agent: str = UA) -> bytes | None:
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": user_agent})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            if e.code in (429, 503) and attempt < retries:
                time.sleep(1.5 * (attempt + 1))
            elif attempt < retries:
                time.sleep(0.6 * (attempt + 1))
        except Exception:
            if attempt < retries:
                time.sleep(0.6 * (attempt + 1))
    return None


def _parse_wd_year(time_str: str) -> int | None:
    m = re.match(r"^\+?(\d{4})", time_str or "")
    if m:
        yr = int(m.group(1))
        if 1920 <= yr <= 2027:
            return yr
    return None


def _word_in_norm(needle: str, haystack: str) -> bool:
    nn = norm_text(needle)
    nh = norm_text(haystack)
    if len(nn) < 3 or not nh:
        return False
    return bool(re.search(rf"(?:^|\s){re.escape(nn)}(?:$|\s)", nh))


def _load_input_json_map(inputs_dir: Path) -> tuple[dict[str, str], dict[str, list[str]]]:
    """Optional canonical artist/title casing from sibling input.json (if present)."""
    ij_path = inputs_dir.parent / "input.json"
    slug_to_artist: dict[str, str] = {}
    slug_to_titles: dict[str, list[str]] = {}
    if not ij_path.exists():
        return slug_to_artist, slug_to_titles
    try:
        data = json.loads(ij_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            for art, songs in data.items():
                slug = re.sub(r"[^a-z0-9]+", "-", norm_text(art)).strip("-")
                if slug:
                    slug_to_artist[slug] = art.strip()
                    if isinstance(songs, list):
                        slug_to_titles[slug] = [str(s).strip() for s in songs if str(s).strip()]
    except Exception:
        pass
    return slug_to_artist, slug_to_titles


def clean_track_from_source(
    artist: str,
    title: str,
    src_path: Path | None,
    inputs_dir: Path | None,
    slug_to_artist: dict[str, str],
    slug_to_titles: dict[str, list[str]],
) -> tuple[str, str]:
    """Recover clean canonical (artist, title) from curated inputs/<artist>/<Artist> - <Title>.ext."""
    from pipeline import SEPARATOR_RE, clean_text

    if src_path is not None:
        folder_slug = ""
        if inputs_dir is not None:
            try:
                rel = src_path.relative_to(inputs_dir)
                if len(rel.parts) >= 2:
                    folder_slug = rel.parts[0]
            except ValueError:
                pass
        canon_folder_art = slug_to_artist.get(folder_slug, "")
        raw_stem = YT_ID_RE.sub("", src_path.stem).strip()
        parts = SEPARATOR_RE.split(raw_stem, maxsplit=1)
        if len(parts) == 2 and parts[0].strip() and parts[1].strip():
            fa = CHANNEL_SUFFIX_RE.sub("", clean_text(parts[0])).strip() or clean_text(parts[0])
            ft = clean_text(parts[1])
            best_a = canon_folder_art if (canon_folder_art and (norm_text(canon_folder_art) == norm_text(fa) or artists_overlap(canon_folder_art, fa))) else fa
            # Prefer exact French casing from input.json when normalized title matches identically
            if folder_slug and folder_slug in slug_to_titles:
                nft = norm_text(ft)
                for cand in slug_to_titles[folder_slug]:
                    if norm_text(cand) == nft:
                        ft = cand
                        break
            if best_a and ft:
                return best_a, ft
        elif canon_folder_art:
            ft = clean_text(raw_stem)
            if folder_slug in slug_to_titles:
                nft = norm_text(ft)
                for cand in slug_to_titles[folder_slug]:
                    if norm_text(cand) == nft:
                        ft = cand
                        break
            if ft:
                return canon_folder_art, ft

    ca, ct = clean_artist_and_title(artist, title)
    return ca or artist, ct or title


_WIKI_LOCK = threading.Lock()
_WIKI_NEXT_TS = 0.0


def _wiki_get_json(url: str) -> dict[str, Any] | None:
    """Polite rate-limited Wikimedia API getter (<= 10 req/s)."""
    global _WIKI_NEXT_TS
    with _WIKI_LOCK:
        now = time.monotonic()
        wait = _WIKI_NEXT_TS - now
        if wait > 0:
            time.sleep(wait)
        _WIKI_NEXT_TS = time.monotonic() + 0.10
    raw = _http_get(url, timeout=12.0, retries=3, user_agent=WIKI_UA)
    if not raw:
        return None
    try:
        return json.loads(raw.decode("utf-8"))
    except Exception:
        return None


def _wiki_search_pages(artist: str, title: str) -> list[dict[str, Any]] | None:
    """Search fr.wikipedia.org for candidate song pages with QID + 2-sentence lead extract."""
    ct = clean_title_for_search(title)
    pa = primary_artist(artist)
    any_ok = False
    last_pages: list[dict[str, Any]] = []
    for q in (f'"{ct}" {pa}', f"{ct} {pa} chanson"):
        params = urllib.parse.urlencode({
            "action": "query",
            "generator": "search",
            "gsrsearch": q,
            "gsrlimit": "6",
            "prop": "pageprops|extracts",
            "ppprop": "wikibase_item",
            "exintro": "1",
            "explaintext": "1",
            "exsentences": "2",
            "exlimit": "max",
            "format": "json",
            "redirects": "1",
        })
        data = _wiki_get_json("https://fr.wikipedia.org/w/api.php?" + params)
        if data is None:
            continue
        any_ok = True
        pages = list((data.get("query") or {}).get("pages", {}).values())
        pages.sort(key=lambda p: p.get("index", 999))
        last_pages = pages
        if any(titles_match(ct, re.sub(r"\s*\([^)]*\)\s*$", "", p.get("title", "")).strip()) for p in pages):
            return [
                {
                    "title": p.get("title", ""),
                    "qid": (p.get("pageprops") or {}).get("wikibase_item", ""),
                    "extract": p.get("extract", ""),
                }
                for p in pages
            ]
    if not any_ok:
        return None
    return [
        {
            "title": p.get("title", ""),
            "qid": (p.get("pageprops") or {}).get("wikibase_item", ""),
            "extract": p.get("extract", ""),
        }
        for p in last_pages
    ]


def _fetch_wd_entities_batch(qids: list[str]) -> dict[str, Any]:
    """Batch fetch Wikidata entities (claims + fr/en labels, 50 QIDs per HTTP call)."""
    out: dict[str, Any] = {}
    uniq = [q for q in dict.fromkeys(qids) if q]
    for i in range(0, len(uniq), 50):
        chunk = uniq[i : i + 50]
        params = urllib.parse.urlencode({
            "action": "wbgetentities",
            "ids": "|".join(chunk),
            "props": "claims|labels",
            "languages": "fr|en",
            "format": "json",
        })
        data = _wiki_get_json("https://www.wikidata.org/w/api.php?" + params)
        if data and isinstance(data.get("entities"), dict):
            out.update(data["entities"])
    return out


def _wd_label(ent: dict[str, Any]) -> str:
    labs = ent.get("labels") or {}
    return ((labs.get("fr") or labs.get("en")) or {}).get("value", "")


INFOBOX_YR_RE = re.compile(
    r"^\s*\|\s*(?:sorti(?:e)?|date|parution|publication|enregistr[ée](?:e)?|enregistrement)\s*=\s*(.+)$",
    re.I | re.M,
)
YEAR_4_RE = re.compile(r"\b(19[2-9]\d|20[0-2]\d)\b")


def extract_infobox_year(wikitext: str) -> int | None:
    """Extract earliest original release year from a Wikipedia FR song infobox (section 0 wikitext)."""
    if not wikitext:
        return None
    yrs: list[int] = []
    for m in INFOBOX_YR_RE.finditer(wikitext):
        for ym in YEAR_4_RE.finditer(m.group(1)):
            y = int(ym.group(1))
            if 1920 <= y <= 2027:
                yrs.append(y)
    if yrs:
        return min(yrs)
    prose = re.split(r"\brepris(?:e|es)?\b", wikitext, maxsplit=1, flags=re.I)[0]
    m_l = LEAD_YEAR_RE.search(prose)
    if m_l:
        ly = int(m_l.group(1))
        if 1920 <= ly <= 2027:
            return ly
    return None


def _fetch_wiki_infobox_years_batch(titles: list[str]) -> dict[str, int]:
    """Batch-fetch Wikipedia FR section 0 wikitext (50 pages/req) and parse infobox release year (0 on miss)."""
    out: dict[str, int] = {}
    uniq = [t for t in dict.fromkeys(titles) if t]
    for i in range(0, len(uniq), 50):
        chunk = uniq[i : i + 50]
        params = urllib.parse.urlencode({
            "action": "query",
            "titles": "|".join(chunk),
            "prop": "revisions",
            "rvprop": "content",
            "rvslots": "main",
            "rvsection": "0",
            "format": "json",
            "redirects": "1",
        })
        data = _wiki_get_json("https://fr.wikipedia.org/w/api.php?" + params)
        if not data:
            continue
        for pg in (data.get("query") or {}).get("pages", {}).values():
            pt = pg.get("title", "")
            revs = pg.get("revisions") or []
            wt = ((revs[0].get("slots") or {}).get("main") or {}).get("*", "") if revs else ""
            if pt:
                out[pt] = extract_infobox_year(wt) or 0
        for req_t in chunk:
            out.setdefault(req_t, 0)
    return out


def extract_wiki_original_year(
    artist: str,
    title: str,
    pages: list[dict[str, Any]],
    wd_entities: dict[str, Any],
    perf_labels: dict[str, str],
    infobox_years: dict[str, int] | None = None,
) -> int | None:
    """Resolve verified original release year from Wikipedia FR candidates + Wikidata claims (cover-safe)."""
    ct = clean_title_for_search(title)
    pa = primary_artist(artist)
    for is_album_pass in (False, True):
        for p in pages:
            pt = p.get("title", "")
            pt_clean = re.sub(r"\s*\([^)]*\)\s*$", "", pt).strip()
            if not titles_match(ct, pt_clean):
                continue
            qid = p.get("qid", "")
            ent = wd_entities.get(qid) or {}
            claims = ent.get("claims") or {}
            p31s = {
                c["mainsnak"]["datavalue"]["value"]["id"]
                for c in claims.get("P31", [])
                if "datavalue" in c.get("mainsnak", {}) and isinstance(c["mainsnak"]["datavalue"].get("value"), dict)
            }
            is_song = bool(p31s & WIKI_SONG_P31)
            is_album = bool(p31s & WIKI_ALBUM_P31) and norm_text(pt_clean) == norm_text(ct)
            if (not is_album_pass and not is_song) or (is_album_pass and not is_album):
                continue

            extract = p.get("extract", "")
            lead_before_cover = re.split(r"\brepris(?:e|es)?\b", extract, maxsplit=1, flags=re.I)[0]
            lead_mentions_art = _word_in_norm(pa, lead_before_cover) or _word_in_norm(artist, lead_before_cover)

            main_yrs = [
                y
                for c in claims.get("P577", [])
                if (y := _parse_wd_year(((c.get("mainsnak") or {}).get("datavalue") or {}).get("value", {}).get("time", "")))
            ]
            main_yr = min(main_yrs) if main_yrs else None
            if main_yr is None and is_song:
                inc_yrs = [
                    y
                    for c in claims.get("P571", [])
                    if (y := _parse_wd_year(((c.get("mainsnak") or {}).get("datavalue") or {}).get("value", {}).get("time", "")))
                ]
                if inc_yrs:
                    main_yr = min(inc_yrs)
                elif infobox_years and (infobox_years.get(pt) or 0) >= 1920:
                    main_yr = int(infobox_years[pt])
                else:
                    m_lead = LEAD_YEAR_RE.search(lead_before_cover)
                    if m_lead:
                        ly = int(m_lead.group(1))
                        if 1920 <= ly <= 2027:
                            main_yr = ly

            p175_claims = [
                c
                for c in claims.get("P175", [])
                if "datavalue" in c.get("mainsnak", {}) and isinstance(c["mainsnak"]["datavalue"].get("value"), dict)
            ]
            unqual_total = sum(1 for c in p175_claims if not c.get("qualifiers", {}).get("P577"))

            unqual_idx = 0
            for c in p175_claims:
                pqid = c["mainsnak"]["datavalue"]["value"].get("id", "")
                pname = perf_labels.get(pqid, "")
                qual_yrs = [
                    y
                    for q in c.get("qualifiers", {}).get("P577", [])
                    if (y := _parse_wd_year((q.get("datavalue") or {}).get("value", {}).get("time", "")))
                ]
                is_unqual = not qual_yrs
                if pname and (artists_overlap(pa, pname) or artists_overlap(artist, pname)):
                    if qual_yrs:
                        # Wikidata explicitly tagged this cover performer with their cover year (e.g. M. Pokora 2012)
                        return min(qual_yrs)
                    if (unqual_idx == 0 and (unqual_total == 1 or lead_mentions_art)) or lead_mentions_art:
                        if main_yr is not None:
                            return main_yr
                if is_unqual:
                    unqual_idx += 1

            if not p175_claims and lead_mentions_art and main_yr is not None:
                return main_yr
    return None


_ITUNES_LOCK = threading.Lock()
_ITUNES_NEXT_TS = 0.0


def fetch_itunes_year_clean(artist: str, title: str) -> int | None:
    """Polite rate-limited iTunes FR lookup (~19 req/min to stay under Apple's 20 req/min cap)."""
    global _ITUNES_NEXT_TS
    pa, ct = clean_artist_and_title(artist, title)
    q = urllib.parse.urlencode({
        "term": f"{pa} {ct}",
        "country": "FR",
        "media": "music",
        "entity": "song",
        "limit": 25,
    })
    with _ITUNES_LOCK:
        now = time.monotonic()
        wait = _ITUNES_NEXT_TS - now
        if wait > 0:
            time.sleep(wait)
        _ITUNES_NEXT_TS = time.monotonic() + 3.15
    raw = _http_get(f"https://itunes.apple.com/search?{q}", timeout=10.0, retries=2)
    if raw is None:
        return None
    try:
        results = json.loads(raw.decode("utf-8")).get("results", [])
    except Exception:
        return None
    years: list[int] = []
    for item in results:
        ia = str(item.get("artistName", ""))
        it = str(item.get("trackName", ""))
        ic = norm_text(str(item.get("collectionName", "")))
        if any(bad in f"{norm_text(ia)} {ic}" for bad in ("karaoke", "tribute", "made famous", "instrumental cover")):
            continue
        if not (artists_overlap(pa, ia) or artists_overlap(artist, ia)):
            continue
        if not titles_match(ct, it):
            continue
        rd = str(item.get("releaseDate", ""))
        if len(rd) >= 4 and rd[:4].isdigit():
            yr = int(rd[:4])
            if 1920 <= yr <= 2027:
                years.append(yr)
    return min(years) if years else 0


_MB_LOCK = threading.Lock()
_MB_NEXT_TS = 0.0


def fetch_musicbrainz_year(artist: str, title: str) -> int | None:
    """Strictly 1 req/s MusicBrainz recording first-release-date lookup (None on network err, 0 on miss)."""
    global _MB_NEXT_TS
    pa, ct = clean_artist_and_title(artist, title)
    ct_q = ct.replace('"', "").strip()
    pa_q = pa.replace('"', "").strip()
    q = urllib.parse.urlencode({
        "query": f'recording:"{ct_q}" AND artist:"{pa_q}"',
        "fmt": "json",
        "limit": "15",
    })
    url = f"https://musicbrainz.org/ws/2/recording/?{q}"
    for attempt in range(3):
        with _MB_LOCK:
            now = time.monotonic()
            wait = _MB_NEXT_TS - now
            if wait > 0:
                time.sleep(wait)
            _MB_NEXT_TS = time.monotonic() + 1.35
        raw = _http_get(url, timeout=12.0, retries=1, user_agent=WIKI_UA)
        if raw is None:
            time.sleep(2.0 * (attempt + 1))
            continue
        try:
            recs = json.loads(raw.decode("utf-8")).get("recordings", [])
        except Exception:
            continue
        years: list[int] = []
        for rec in recs:
            ac = "".join(
                (a.get("name", "") if isinstance(a, dict) else "") + (a.get("joinphrase", "") if isinstance(a, dict) else "")
                for a in rec.get("artist-credit", [])
            )
            rt = str(rec.get("title", ""))
            if not (artists_overlap(pa, ac) or artists_overlap(artist, ac)):
                continue
            if not titles_match(ct, rt):
                continue
            frd = str(rec.get("first-release-date") or "")
            if len(frd) >= 4 and frd[:4].isdigit():
                yr = int(frd[:4])
                if 1920 <= yr <= 2027:
                    years.append(yr)
        return min(years) if years else 0
    return None


REISSUE_ALBUM_RE = re.compile(
    r"\b(?:best\s*of|compil|int[ée]grale|essentiel|greatest|gold|antholog|remaster|anniversaire|"
    r"hits|succ[èe]s|collection|live|tourn[ée]e|meilleur|[2-6]0\s*ans|platinum|master\s*s[ée]rie|"
    r"r[ée]trospect|deluxe|collector|r[ée][ée]dition|enfoir[ée]s|plus\s+belles\s+chansons|"
    r"plus\s+grands|grandes\s+chansons|chansons\s+d['’]or|indispensables|incontournables|tubes|coffret)\b",
    re.I,
)


def _is_reissue_album(album_title: str) -> bool:
    return bool(REISSUE_ALBUM_RE.search(album_title or ""))


def fetch_deezer_album_info(track_id: int) -> dict[str, Any] | None:
    """Return {'year': int, 'album': str} for a matched Deezer track ID (None on network error)."""
    if not track_id:
        return {"year": 0, "album": ""}
    payload = _deezer_get_json(f"https://api.deezer.com/track/{track_id}")
    if payload is None:
        return None
    alb = payload.get("album") or {}
    rd = str(payload.get("release_date") or alb.get("release_date") or "")
    yr = 0
    if len(rd) >= 4 and rd[:4].isdigit():
        y = int(rd[:4])
        if 1920 <= y <= 2027:
            yr = y
    return {"year": yr, "album": str(alb.get("title") or "")}


def _dz_cached_year(val: Any) -> int | None:
    if isinstance(val, dict):
        y = val.get("year")
        return int(y) if isinstance(y, int) and y > 0 else None
    return int(val) if isinstance(val, int) and val > 0 else None


def resolve_original_year(
    wiki_yr: int | None,
    itunes_yr: int | None,
    mb_yr: int | None,
    dz_yr: int | None,
    fallback_yr: int | None,
) -> tuple[int | None, str]:
    """Pick the most trustworthy original release year across multi-source evidence."""
    w = wiki_yr if (wiki_yr and 1920 <= wiki_yr <= 2027) else None
    it = itunes_yr if (itunes_yr and 1920 <= itunes_yr <= 2027) else None
    mb = mb_yr if (mb_yr and 1920 <= mb_yr <= 2027) else None
    dz = dz_yr if (dz_yr and 1920 <= dz_yr <= 2027) else None

    if w is not None:
        # Guard against rare Wikidata reissue date ONLY if MusicBrainz ALSO shows a much earlier original
        if mb is not None and mb <= w - 8:
            return mb, "wiki_reissue_guard"
        return w, "wikidata"

    cands = [(y, name) for y, name in ((mb, "musicbrainz"), (it, "itunes"), (dz, "deezer")) if y is not None]
    if cands:
        best_y, best_src = min(cands, key=lambda x: x[0])
        return best_y, best_src
    return fallback_yr, "fallback"


def _load_year_sources_cache(path: Path) -> dict[str, Any]:
    if path.exists():
        try:
            d = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                for k in ("wiki_pages", "wd_entities", "wd_perf_labels", "wiki_infobox_years", "itunes", "musicbrainz", "deezer_year"):
                    d.setdefault(k, {})
                return d
        except Exception:
            pass
    return {"wiki_pages": {}, "wd_entities": {}, "wd_perf_labels": {}, "wiki_infobox_years": {}, "itunes": {}, "musicbrainz": {}, "deezer_year": {}}


def repair_metadata_and_years(
    data_dir: Path,
    inputs_dir: Path | None,
    year_cache_path: Path,
    pop_cache_path: Path,
    workers: int = 6,
    skip_mb: bool = False,
) -> dict[str, Any]:
    """Clean YouTube artist/title tags and resolve true original release years (zero GPU)."""
    from pipeline import file_fingerprint

    t0 = time.perf_counter()
    cat_path = data_dir / "catalog.json"
    cat = json.loads(cat_path.read_text(encoding="utf-8"))
    tracks: list[dict[str, Any]] = cat.get("tracks", [])

    # Step 0A: Clean artist & title from inputs/<artist>/<Artist> - <Title>.ext + input.json
    fp_to_path: dict[str, Path] = {}
    slug_to_artist: dict[str, str] = {}
    slug_to_titles: dict[str, list[str]] = {}
    if inputs_dir and inputs_dir.exists():
        slug_to_artist, slug_to_titles = _load_input_json_map(inputs_dir)
        for p in inputs_dir.rglob("*"):
            if p.is_file() and p.suffix.lower() in AUDIO_EXTS:
                fp_to_path[file_fingerprint(p)] = p

    art_fixed = 0
    tit_fixed = 0
    for t in tracks:
        old_a, old_t = t.get("artist", ""), t.get("title", "")
        new_a, new_t = clean_track_from_source(
            old_a, old_t, fp_to_path.get(t["id"]), inputs_dir, slug_to_artist, slug_to_titles
        )
        if new_a != old_a:
            t["artist"] = new_a
            art_fixed += 1
        if new_t != old_t:
            t["title"] = new_t
            tit_fixed += 1
    print(f"[repair] Cleaned tags: {art_fixed} artists, {tit_fixed} titles ({time.perf_counter()-t0:.1f}s)", flush=True)

    ycache = _load_year_sources_cache(year_cache_path)
    lock = threading.Lock()

    # Step 0B-1: Wikipedia FR search for all tracks
    wiki_todo = []
    for t in tracks:
        k = f"{norm_text(t['artist'])}||{norm_text(t['title'])}"
        if k not in ycache["wiki_pages"]:
            wiki_todo.append((k, t["artist"], t["title"]))
    wiki_todo = list({x[0]: x for x in wiki_todo}.values())
    print(f"[repair] Stage 1/4 Wikipedia FR search: {len(wiki_todo)} to fetch ({len(tracks) - len(wiki_todo)} cached)", flush=True)

    if wiki_todo:
        done_w = 0

        def _work_wiki(item: tuple[str, str, str]) -> tuple[str, list[dict[str, Any]] | None]:
            k, a, ti = item
            return k, _wiki_search_pages(a, ti)

        with ThreadPoolExecutor(max_workers=min(6, workers)) as ex:
            for fut in as_completed([ex.submit(_work_wiki, it) for it in wiki_todo]):
                k, pages = fut.result()
                with lock:
                    if pages is not None:
                        ycache["wiki_pages"][k] = pages
                    done_w += 1
                    if done_w % 150 == 0:
                        _save_cache(year_cache_path, ycache)
                        print(f"  [wiki-search] {done_w}/{len(wiki_todo)} ({time.perf_counter()-t0:.0f}s)", flush=True)
        _save_cache(year_cache_path, ycache)

    # Batch-fetch Wikidata entities for all candidate QIDs (50 QIDs per request!)
    cand_qids = [
        p["qid"]
        for pages in ycache["wiki_pages"].values()
        for p in (pages or [])
        if p.get("qid") and p["qid"] not in ycache["wd_entities"]
    ]
    cand_qids = list(dict.fromkeys(cand_qids))
    if cand_qids:
        print(f"[repair] Stage 1b/4 Wikidata batch entities: {len(cand_qids)} QIDs (~{(len(cand_qids)+49)//50} reqs)", flush=True)
        fetched = _fetch_wd_entities_batch(cand_qids)
        for qid, ent in fetched.items():
            claims = ent.get("claims") or {}
            # Store compact claims only (P31, P577, P571, P175) to keep cache tiny & fast
            ycache["wd_entities"][qid] = {
                "claims": {pk: claims[pk] for pk in ("P31", "P577", "P571", "P175") if pk in claims}
            }
        _save_cache(year_cache_path, ycache)

    # Batch-fetch performer labels for all P175 QIDs
    perf_qids = [
        c["mainsnak"]["datavalue"]["value"]["id"]
        for ent in ycache["wd_entities"].values()
        for c in (ent.get("claims") or {}).get("P175", [])
        if "datavalue" in c.get("mainsnak", {})
        and isinstance(c["mainsnak"]["datavalue"].get("value"), dict)
        and c["mainsnak"]["datavalue"]["value"].get("id") not in ycache["wd_perf_labels"]
    ]
    perf_qids = list(dict.fromkeys(perf_qids))
    if perf_qids:
        print(f"[repair] Stage 1c/4 Wikidata performer labels: {len(perf_qids)} QIDs", flush=True)
        fetched_p = _fetch_wd_entities_batch(perf_qids)
        for qid, ent in fetched_p.items():
            ycache["wd_perf_labels"][qid] = _wd_label(ent)
        _save_cache(year_cache_path, ycache)

    # Stage 1d/4: Batch-fetch Wikipedia FR infobox section 0 for verified song pages missing Wikidata P577
    ib_todo: list[str] = []
    for t in tracks:
        k = f"{norm_text(t['artist'])}||{norm_text(t['title'])}"
        pages = ycache["wiki_pages"].get(k) or []
        if extract_wiki_original_year(t["artist"], t["title"], pages, ycache["wd_entities"], ycache["wd_perf_labels"], ycache["wiki_infobox_years"]):
            continue
        ct = clean_title_for_search(t["title"])
        pa = primary_artist(t["artist"])
        for p in pages:
            pt = p.get("title", "")
            if not pt or pt in ycache["wiki_infobox_years"]:
                continue
            pt_clean = re.sub(r"\s*\([^)]*\)\s*$", "", pt).strip()
            if not titles_match(ct, pt_clean):
                continue
            ent = ycache["wd_entities"].get(p.get("qid", "")) or {}
            claims = ent.get("claims") or {}
            p31s = {
                c["mainsnak"]["datavalue"]["value"]["id"]
                for c in claims.get("P31", [])
                if "datavalue" in c.get("mainsnak", {}) and isinstance(c["mainsnak"]["datavalue"].get("value"), dict)
            }
            if not (p31s & WIKI_SONG_P31):
                continue
            perfs = [
                ycache["wd_perf_labels"].get(c["mainsnak"]["datavalue"]["value"].get("id", ""), "")
                for c in claims.get("P175", [])
                if "datavalue" in c.get("mainsnak", {}) and isinstance(c["mainsnak"]["datavalue"].get("value"), dict)
            ]
            lead = re.split(r"\brepris(?:e|es)?\b", p.get("extract", ""), maxsplit=1, flags=re.I)[0]
            if any(artists_overlap(pa, pf) for pf in perfs if pf) or _word_in_norm(pa, lead):
                ib_todo.append(pt)
                break
    ib_todo = list(dict.fromkeys(ib_todo))
    if ib_todo:
        print(f"[repair] Stage 1d/4 Wikipedia FR infobox fallback (missing P577): {len(ib_todo)} pages", flush=True)
        ycache["wiki_infobox_years"].update(_fetch_wiki_infobox_years_batch(ib_todo))
        _save_cache(year_cache_path, ycache)

    wiki_years: dict[str, int | None] = {}
    for t in tracks:
        k = f"{norm_text(t['artist'])}||{norm_text(t['title'])}"
        pages = ycache["wiki_pages"].get(k) or []
        wiki_years[k] = extract_wiki_original_year(
            t["artist"], t["title"], pages, ycache["wd_entities"], ycache["wd_perf_labels"], ycache["wiki_infobox_years"]
        )
    wiki_hits = sum(1 for t in tracks if wiki_years.get(f"{norm_text(t['artist'])}||{norm_text(t['title'])}"))
    print(f"[repair] Wikipedia/Wikidata verified hits: {wiki_hits}/{len(tracks)} ({time.perf_counter()-t0:.0f}s)", flush=True)

    # Step 0B-2: Fast Deezer album date + album title check on ALL non-Wiki tracks (~7 req/s -> ~70s)
    pop_cache = _load_cache(pop_cache_path)
    dz_todo = []
    for t in tracks:
        k = f"{norm_text(t['artist'])}||{norm_text(t['title'])}"
        if wiki_years.get(k) is not None or k in ycache["deezer_year"]:
            continue
        dz_info = pop_cache["deezer_tracks"].get(k) or {}
        tid = int(dz_info.get("track_id") or 0)
        dz_todo.append((k, t["artist"], t["title"], tid))
    dz_todo = list({x[0]: x for x in dz_todo}.values())
    print(f"[repair] Stage 2/4 Deezer album dates (non-Wiki tracks): {len(dz_todo)} tracks (~{len(dz_todo)*0.16:.0f}s)", flush=True)
    if dz_todo:
        done_dz = 0

        def _work_dz_yr(item: tuple[str, str, str, int]) -> tuple[str, dict[str, Any] | None]:
            k, a, ti, tid = item
            if not tid:
                dz = fetch_deezer_track(a, ti)
                if dz is None:
                    return k, None
                tid = int(dz.get("track_id") or 0)
            return k, fetch_deezer_album_info(tid) if tid else {"year": 0, "album": ""}

        with ThreadPoolExecutor(max_workers=3) as ex:
            for fut in as_completed([ex.submit(_work_dz_yr, it) for it in dz_todo]):
                k, info = fut.result()
                with lock:
                    if info is not None:
                        ycache["deezer_year"][k] = info
                    done_dz += 1
                    if done_dz % 100 == 0:
                        _save_cache(year_cache_path, ycache)
                        print(f"  [deezer-dates] {done_dz}/{len(dz_todo)} ({time.perf_counter()-t0:.0f}s)", flush=True)
        _save_cache(year_cache_path, ycache)

    # Estimate each artist's earliest known year across Wiki + Deezer + cached MB to flag Best-Of/remasters
    artist_min_yr: dict[str, int] = {}
    for t in tracks:
        k = f"{norm_text(t['artist'])}||{norm_text(t['title'])}"
        ak = norm_text(primary_artist(t["artist"]))
        for y in (wiki_years.get(k), _dz_cached_year(ycache["deezer_year"].get(k)), ycache["musicbrainz"].get(k)):
            if isinstance(y, int) and 1920 <= y <= 2027:
                if ak not in artist_min_yr or y < artist_min_yr[ak]:
                    artist_min_yr[ak] = y

    # Step 0B-3: Surgical MusicBrainz ONLY on non-Wiki tracks that are missing, Best-Of/remaster, or suspiciously late
    mb_todo = []
    for t in tracks:
        k = f"{norm_text(t['artist'])}||{norm_text(t['title'])}"
        if wiki_years.get(k) is not None or k in ycache["musicbrainz"]:
            continue
        dz_val = ycache["deezer_year"].get(k)
        dz_yr = _dz_cached_year(dz_val) or 0
        dz_alb = dz_val.get("album", "") if isinstance(dz_val, dict) else ""
        ak = norm_text(primary_artist(t["artist"]))
        a_min = artist_min_yr.get(ak, 2027)
        need_mb = (
            not dz_yr
            or _is_reissue_album(dz_alb)
            or (dz_yr >= 1995 and a_min <= 1995)
            or (dz_yr >= 2005 and (dz_yr - a_min) >= 10)
        )
        if need_mb:
            mb_todo.append((k, t["artist"], t["title"]))
    mb_todo = list({x[0]: x for x in mb_todo}.values())
    if skip_mb:
        print(f"[repair] Stage 3/4 MusicBrainz skipped (--skip-mb, {len(mb_todo)} deferred)", flush=True)
    else:
        print(f"[repair] Stage 3/4 MusicBrainz targeted lookup (misses + reissues): {len(mb_todo)} tracks (~{len(mb_todo)*1.5/60:.1f} min)", flush=True)
        if mb_todo:
            consec_err = 0
            for idx, (k, a, ti) in enumerate(mb_todo, start=1):
                yr = fetch_musicbrainz_year(a, ti)
                if yr is not None:
                    ycache["musicbrainz"][k] = yr
                    consec_err = 0
                else:
                    consec_err += 1
                    if consec_err >= 5:
                        print(f"  [musicbrainz] 5 consecutive 503/errors at {idx}/{len(mb_todo)} — circuit-breaker triggered, continuing cleanly.", flush=True)
                        break
                if idx % 25 == 0:
                    _save_cache(year_cache_path, ycache)
                    mb_hits = sum(1 for v in ycache["musicbrainz"].values() if isinstance(v, int) and v > 0)
                    print(f"  [musicbrainz] {idx}/{len(mb_todo)} | hits={mb_hits} ({time.perf_counter()-t0:.0f}s)", flush=True)
            _save_cache(year_cache_path, ycache)

    # Seed clean non-Wiki matches from legacy year_cache.json (never overrides Wikidata)
    legacy_yc_path = year_cache_path.parent / "year_cache.json"
    leg_yc: dict[str, Any] = {}
    if legacy_yc_path.exists():
        try:
            leg_yc = json.loads(legacy_yc_path.read_text(encoding="utf-8"))
        except Exception:
            leg_yc = {}

    # Step 0B-4: Polite iTunes FR fallback ONLY for tracks STILL missing after Wiki + Deezer + MusicBrainz
    it_todo = []
    for t in tracks:
        k = f"{norm_text(t['artist'])}||{norm_text(t['title'])}"
        if wiki_years.get(k) or _dz_cached_year(ycache["deezer_year"].get(k)) or (ycache["musicbrainz"].get(k) or 0):
            continue
        if k not in ycache["itunes"]:
            it_todo.append((k, t["artist"], t["title"]))
    it_todo = list({x[0]: x for x in it_todo}.values())
    print(f"[repair] Stage 4/4 iTunes FR fallback (all-source misses): {len(it_todo)} tracks", flush=True)
    if it_todo:
        for idx, (k, a, ti) in enumerate(it_todo, start=1):
            yr = fetch_itunes_year_clean(a, ti)
            if yr is not None:
                ycache["itunes"][k] = yr
            if idx % 15 == 0:
                _save_cache(year_cache_path, ycache)
        _save_cache(year_cache_path, ycache)

    # Apply resolved original years to catalog.json
    src_counts: dict[str, int] = {}
    years_changed = 0
    years_earlier = 0
    years_later = 0
    years_filled = 0
    for t in tracks:
        k = f"{norm_text(t['artist'])}||{norm_text(t['title'])}"
        old_y = t.get("year")
        it_y = ycache["itunes"].get(k) or None
        if not it_y and k in leg_yc:
            lv = leg_yc[k]
            ly = lv if isinstance(lv, int) else (lv.get("year") if isinstance(lv, dict) else None)
            if isinstance(ly, int) and 1920 <= ly <= 2027:
                it_y = ly
        new_y, src = resolve_original_year(
            wiki_years.get(k),
            it_y,
            ycache["musicbrainz"].get(k) or None,
            _dz_cached_year(ycache["deezer_year"].get(k)),
            old_y,
        )
        src_counts[src] = src_counts.get(src, 0) + 1
        if new_y != old_y:
            years_changed += 1
            if old_y is None and new_y is not None:
                years_filled += 1
            elif old_y and new_y and new_y < old_y:
                years_earlier += 1
            elif old_y and new_y and new_y > old_y:
                years_later += 1
            t["year"] = new_y
            t["decade"] = f"{(int(new_y) // 10) * 10}s" if new_y else None

    tmp_cat = cat_path.with_suffix(".json.tmp")
    tmp_cat.write_text(json.dumps(cat, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp_cat, cat_path)

    # Mirror cleaned artist/title/year/decade into each track's meta.json immediately
    for t in tracks:
        mp = data_dir / "tracks" / t["id"] / "meta.json"
        if not mp.exists():
            continue
        try:
            m = json.loads(mp.read_text(encoding="utf-8"))
            entry = m.get("entry")
            if isinstance(entry, dict):
                for mk in ("artist", "title", "year", "decade"):
                    entry[mk] = t.get(mk)
                tmp_m = mp.with_suffix(".json.tmp")
                tmp_m.write_text(json.dumps(m, ensure_ascii=False, indent=2), encoding="utf-8")
                os.replace(tmp_m, mp)
        except Exception:
            pass

    summary = {
        "total": len(tracks),
        "artists_cleaned": art_fixed,
        "titles_cleaned": tit_fixed,
        "years_changed": years_changed,
        "years_earlier": years_earlier,
        "years_later": years_later,
        "years_filled": years_filled,
        "year_sources": src_counts,
        "elapsed_sec": round(time.perf_counter() - t0, 1),
    }
    print(f"[repair] DONE in {summary['elapsed_sec']}s: {json.dumps(summary, ensure_ascii=False)}", flush=True)
    return summary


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

    # Clean artist/title from YouTube filename beats noisy YouTube uploader ID3 tag
    src_fake = Path("inputs/bruno-pelletier/Bruno Pelletier - Le Temps des cathédrales [I6tuTye9Cgc].mp3")
    assert clean_track_from_source(
        "BrunoPelletier1",
        "Le temps des cathédrales",
        src_fake,
        Path("inputs"),
        {"bruno-pelletier": "Bruno Pelletier"},
        {"bruno-pelletier": ["Le Temps des cathédrales"]},
    ) == ("Bruno Pelletier", "Le Temps des cathédrales")

    # Wikidata cover-safe year extraction (original vs P577-qualified cover vs unqualified non-lead cover)
    fake_pages = [{"title": "Envole-moi (chanson)", "qid": "Q3055496", "extract": "Envole-moi est une chanson de Jean-Jacques Goldman sortie en 1984."}]
    fake_wd = {
        "Q3055496": {
            "claims": {
                "P31": [{"mainsnak": {"datavalue": {"value": {"id": "Q134556"}}}}],
                "P577": [{"mainsnak": {"datavalue": {"value": {"time": "+1984-03-01T00:00:00Z"}}}}],
                "P175": [
                    {"mainsnak": {"datavalue": {"value": {"id": "Q44709"}}}},
                    {
                        "mainsnak": {"datavalue": {"value": {"id": "Q380799"}}},
                        "qualifiers": {"P577": [{"datavalue": {"value": {"time": "+2012-10-01T00:00:00Z"}}}]},
                    },
                    {"mainsnak": {"datavalue": {"value": {"id": "Q999999"}}}},
                ],
            }
        }
    }
    fake_perfs = {"Q44709": "Jean-Jacques Goldman", "Q380799": "M. Pokora", "Q999999": "Random Cover Artist"}
    assert extract_wiki_original_year("Jean-Jacques Goldman", "Envole-moi", fake_pages, fake_wd, fake_perfs) == 1984
    assert extract_wiki_original_year("M. Pokora", "Envole-moi", fake_pages, fake_wd, fake_perfs) == 2012
    assert extract_wiki_original_year("Random Cover Artist", "Envole-moi", fake_pages, fake_wd, fake_perfs) is None

    # Wikipedia FR infobox fallback when Wikidata P577 is blank (e.g. Gens du pays -> 1975)
    assert extract_infobox_year("{{Infobox Musique (œuvre)\n| titre = Gens du pays\n| sorti = {{date|24|juin|1975|au Québec}}\n}}") == 1975
    assert _is_reissue_album("Mets donc tes plus belles chansons ensemble") is True

    # Multi-source year resolution: Wikidata original beats iTunes compilation (1986 vs 1989); MB beats remaster
    assert resolve_original_year(1986, 1989, 1989, 1990, 1989) == (1986, "wikidata")
    assert resolve_original_year(None, 2012, 1978, 2012, 2012) == (1978, "musicbrainz")
    assert resolve_original_year(None, None, None, 2015, 2020) == (2015, "deezer")
    print("OK — enrich_catalog self-test passed.")


def main() -> int:
    parser = argparse.ArgumentParser(description="Enrich Jundle catalog.json with clean metadata, original years, and Deezer/SNEP clues")
    parser.add_argument("--data", type=Path, default=Path("web/data"), help="Dossier web/data contenant catalog.json")
    parser.add_argument("--inputs", type=Path, default=Path("inputs"), help="Dossier inputs/ pour nettoyer artistes & titres")
    parser.add_argument("--cache", type=Path, default=Path(".models/popularity_cache.json"), help="Cache JSON Deezer/SNEP")
    parser.add_argument("--year-cache", type=Path, default=Path(".models/year_sources_cache.json"), help="Cache JSON années multi-sources")
    parser.add_argument("--fix-metadata", action="store_true", help="Nettoyer artistes/titres YouTube et réparer les années originales (Wiki/iTunes/MB)")
    parser.add_argument("--skip-mb", action="store_true", help="Ignorer les nouveaux appels MusicBrainz (utilise le cache MB existant)")
    parser.add_argument("--skip-snep", action="store_true", help="Ignorer l'étape SNEP")
    parser.add_argument("--workers", type=int, default=6, help="Concurrence réseau (défaut: 6)")
    parser.add_argument("--self-test", action="store_true", help="Exécuter les vérifications unitaires hors-ligne")
    args = parser.parse_args()
    if args.self_test:
        self_test()
        return 0
    if args.fix_metadata:
        repair_metadata_and_years(args.data, args.inputs, args.year_cache, args.cache, workers=args.workers, skip_mb=args.skip_mb)
    enrich_catalog(args.data, args.cache, skip_snep=args.skip_snep, workers=min(4, args.workers))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
