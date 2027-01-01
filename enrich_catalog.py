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
import shutil
import socket
import threading
import time

socket.setdefaulttimeout(20.0)
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) bandle-fr/1.0"
WIKI_UA = "JundleApp/1.0 (https://github.com/Julienchh/Jundle; julienchh@users.noreply.github.com)"
FEAT_SPLIT_RE = re.compile(r"\s+(?:feat\.?|ft\.?|featuring|avec|with|&|et|x|,|/|，)\s+", re.I)
FEAT_ONLY_RE = re.compile(r"\s+(?:feat\.?|ft\.?|featuring|avec|with)\s+", re.I)
DUO_SPLIT_RE = re.compile(r"\s+(?:feat\.?|ft\.?|featuring|avec|with|&|et|x|,)\s+", re.I)
PAREN_RE = re.compile(r"\s*[\(\[].*?[\)\]]")
TITLE_SEP_RE = re.compile(r"^(.+?)\s+[-–—|]\s+(.+)$")
CHANNEL_SUFFIX_RE = re.compile(r"\s+(?:officiel(?:le)?|official|vevo|topic|music|cha[îi]ne\s+officielle)$", re.I)
YT_ID_RE = re.compile(r"\s*\[([A-Za-z0-9_-]{8,16})\]\s*$")
AUDIO_EXTS = {".mp3", ".flac", ".wav", ".m4a", ".ogg", ".opus"}
WIKI_SONG_P31 = {"Q7366", "Q134556", "Q105543609", "Q207628", "Q2188189", "Q7302866", "Q55850593", "Q1573906"}
WIKI_ALBUM_P31 = {"Q482994", "Q208569", "Q169930"}
LEAD_YEAR_RE = re.compile(
    r"(?:sorti(?:e|s)?|paru(?:e|s)?|publi[ée](?:e|s)?|enregistr[ée](?:e|s)?|cr[ée][ée](?:e|s)?)"
    r"(?:\s+en\s+single|\s+en\s+45\s+tours|\s+sur\s+[^.,;]{1,40})?"
    r"\s+(?:en\s+|le\s+\d{1,2}(?:er)?\s+[a-zéûôàî]+\s+)(19\d{2}|20\d{2})\b",
    re.I,
)

# Standalone French musicals / collectives protected as independent catalog entities
MUSICAL_ARTISTS_NORM = {
    "starmania",
    "notre dame de paris",
    "romeo et juliette",
    "mozart l opera rock",
    "le roi soleil",
    "les dix commandements",
    "cleopatre",
    "1789 les amants de la bastille",
    "moliere l opera urbain",
    "les demoiselles de rochefort",
    "les enfoires",
}

# Fixed band/duo names that contain '&' or 'et' (do NOT treat as one-off collabs)
BAND_AMPERSAND_NORM = {
    "bigflo oli",
    "emile images",
    "david et jonathan",
    "elli jacno",
    "peter et sloane",
    "stone et charden",
    "polo pan",
    "rita mitsouko",
    "les rita mitsouko",
    "debut de soiree",
    "chagrin d amour",
    "compagnie creole",
    "la compagnie creole",
    "images",
    "gold",
    "madame monsieur",
    "brigitte",
    "cats on trees",
    "of monsters and men",
    "christine and the queens",
    "c2c",
    "aaron",
    "lily wood and the prick",
    "lilly wood and the prick",
}

# Normalized spelling/stage-name aliases for reliable Deezer/Wiki/MB lookup
ARTIST_ALIASES_NORM: dict[str, list[str]] = {
    "bobby lapointe": ["boby lapointe"],
    "emile images": ["images", "emile et images"],
    "david et jonathan": ["david jonathan"],
    "m": ["matthieu chedid", "-m-"],
    "les rita mitsouko": ["rita mitsouko"],
    "christine and the queens": ["rahim redcar", "redcar"],
    "fredericks goldman jones": ["jean jacques goldman", "carole fredericks"],
    "jean jacques goldman": ["fredericks goldman jones", "carole fredericks"],
    "charles aznavour": ["aznavour"],
}

# Explicit Deezer search overrides when Deezer credits a duet/OST under the co-singer (e.g. -M- & Vanessa Paradis)
DEEZER_SEARCH_OVERRIDES: dict[str, tuple[str, str]] = {
    "m||la seine": ("Vanessa Paradis", "La Seine"),
}

DEEZER_NON_STUDIO_RE = re.compile(
    r"\b(?:live|en\s+public|concert|olympia|bercy|zenith|stade|tournee|tourn[ée]e|"
    r"acousti(?:c|que)|unplugged|remix|rework|edit\s+mix|sped\s*up|slowed|nightcore|"
    r"karaok[ée]|instrumental|demo|maquette|version\s+20\d\d|20\d\d\s+version|"
    r"re-?recorded|symphonique|orchestral|piano\s+voix|piano\s+solo|session)\b",
    re.I,
)

BASE_ALBUM_STRIP_RE = re.compile(
    r"(?:\s*[-–—:/]\s*|\s*[\(\[]\s*)(?:"
    r"[ée]dition\s+(?:\d+[eè]me\s+)?(?:anniversaire|collector|deluxe|limit[ée]e|sp[ée]ciale|reissue|standard|augment[ée]e)[^)\]]*"
    r"|(?:super\s+)?deluxe(?:\s+edition)?[^)\]]*"
    r"|remaster(?:ed|is[ée](?:e)?)?(?:\s+\d{4})?[^)\]]*"
    r"|\d+(?:th|e|ème)\s+anniversary[^)\]]*"
    r"|bonus\s+track[^)\]]*"
    r"|reissue[^)\]]*"
    r"|expanded(?:\s+edition)?[^)\]]*"
    r"|legacy\s+edition[^)\]]*"
    r")(?:[\)\]]\s*|$)",
    re.I,
)

# Epoch-calibrated ABSOLUTE Deezer rank thresholds: (connu_min, hit_min, culte_min).
# Calibrated against the 1,376-track French catalog so pruning obscure tracks never forces
# mainstream hits into 'pepite' ("Rare").
ABSOLUTE_DECADE_THRESHOLDS: dict[str, tuple[int, int, int]] = {
    "pre1970s": (380_000, 560_000, 700_000),
    "1970s":    (420_000, 600_000, 750_000),
    "1980s":    (460_000, 640_000, 770_000),
    "1990s":    (440_000, 640_000, 770_000),
    "2000s":    (460_000, 630_000, 760_000),
    "2010s":    (520_000, 690_000, 810_000),
    "2020s":    (560_000, 720_000, 825_000),
    "unknown":  (460_000, 640_000, 770_000),
}

FR_TITLE_WORDS = {
    "le", "la", "les", "un", "une", "des", "du", "au", "aux", "ce", "cet", "cette", "ces",
    "je", "tu", "il", "elle", "nous", "vous", "ils", "elles", "moi", "toi", "lui", "eux",
    "mon", "ma", "mes", "ton", "ta", "tes", "son", "sa", "ses", "notre", "votre", "leur",
    "qui", "que", "quoi", "dont", "ou", "quand", "comme", "mais", "pour", "dans", "avec",
    "sans", "sur", "sous", "chez", "vers", "pas", "plus", "tout", "tous", "toute", "toutes",
    "rien", "encore", "toujours", "jamais", "bien", "mal", "trop", "peu", "tres", "ici",
    "est", "sont", "suis", "es", "etais", "etait", "sera", "fait", "faire", "vais", "va",
    "veux", "peux", "sais", "aime", "aimer", "amour", "coeur", "vie", "nuit", "jour",
    "monde", "temps", "soleil", "femme", "homme", "fille", "garcon", "enfant", "chanson",
    "paris", "france", "dieu", "ciel", "terre", "mer", "vent", "pluie", "reve", "reves",
    "yeux", "mains", "mots", "porte", "maison", "rue", "chemin", "fin", "debut", "soir",
    "matin", "demain", "hier", "aujourd", "hui", "petit", "petite", "grand", "grande",
    "beau", "belle", "bon", "bonne", "vieux", "jeune", "seul", "seule", "autre", "meme",
}
EN_TITLE_WORDS = {
    "the", "you", "your", "yours", "my", "mine", "me", "we", "us", "our", "they", "them",
    "their", "he", "him", "his", "she", "her", "it", "its", "this", "that", "these", "those",
    "am", "is", "are", "was", "were", "be", "been", "being", "have", "has", "had", "do",
    "does", "did", "will", "would", "could", "should", "can", "cant", "dont", "wont", "aint",
    "not", "no", "never", "always", "all", "only", "just", "now", "here", "there", "where",
    "when", "why", "how", "what", "who", "with", "without", "from", "into", "out", "down",
    "up", "back", "away", "over", "under", "about", "after", "before", "because", "if",
    "love", "loved", "heart", "soul", "mind", "eyes", "tears", "night", "day", "time",
    "world", "life", "baby", "girl", "boy", "man", "woman", "know", "want", "need", "feel",
    "think", "twice", "power", "alive", "drove", "coming", "going", "falling", "standing",
    "waiting", "running", "flying", "dream", "dreams", "goodbye", "alone", "forever",
    "nothing", "something", "everything", "somebody", "nobody", "home", "light", "fire",
    "rain", "sky", "sun", "moon", "star", "stars", "song", "dance", "kiss", "hold", "stay",
    "leave", "take", "make", "give", "come", "go", "let", "say", "tell", "see", "look",
    "new", "old", "good", "bad", "one", "two", "more", "most", "much", "little", "big",
}

CERT_RANK = {
    "Diamant": 4,
    "Platine": 3,
    "Or": 2,
    "Argent": 1,
}


def norm_text(s: str) -> str:
    s = (s or "").replace("œ", "oe").replace("Œ", "Oe").replace("æ", "ae").replace("Æ", "Ae")
    s = unicodedata.normalize("NFD", s)
    s = "".join(c for c in s if unicodedata.category(c) != "Mn").lower()
    s = re.sub(r"['’`]", " ", s)
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def slugify_artist(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", norm_text(s)).strip("-")


def canonical_album_name(album: str) -> str:
    """Strip edition/remaster/anniversary suffixes so tracks from the same studio album group cleanly."""
    s = (album or "").strip()
    if not s:
        return ""
    for _ in range(3):
        nxt = BASE_ALBUM_STRIP_RE.sub("", s).strip(" -–—:/")
        if nxt == s:
            break
        s = nxt
    return s


def is_likely_english_title(title: str) -> bool:
    """Fast heuristic to spot English titles inside bilingual artists' global Deezer top lists.

    ponytail: token/diacritic heuristic used ONLY when >35% of an artist's Top 20 Deezer tracks
    look English (ceiling: 1-word loanword titles like 'Destin'/'Radio' stay neutral/non-English;
    upgrade path: fetch MusicBrainz work language ISO code).
    """
    raw = clean_title_for_search(title or "")
    if not raw:
        return False
    # French diacritics or French elisions (l', d', j', m', t', s', n', c', qu') strongly indicate French
    if re.search(r"[àâäçéèêëîïôöùûüÿœæ]", raw, re.I):
        return False
    if re.search(r"\b(?:l|d|j|m|t|s|n|c|qu)['’][a-z]", raw, re.I):
        return False
    toks = norm_text(raw).split()
    if not toks:
        return False
    en_hits = sum(1 for w in toks if w in EN_TITLE_WORDS)
    fr_hits = sum(1 for w in toks if w in FR_TITLE_WORDS)
    if en_hits >= 1 and en_hits > fr_hits:
        return True
    if re.search(r"\b(?:i'm|i'll|i've|don't|can't|won't|it's|that's|you're|we're|ain't)\b", raw, re.I):
        return True
    return False


def clean_title_for_search(title: str) -> str:
    base = PAREN_RE.sub("", title or "").strip()
    return base or (title or "").strip()


def primary_artist(artist: str) -> str:
    # Keep fixed '&'/'et' band names intact ("Émile & Images", "David et Jonathan", "Bigflo & Oli")
    stripped = FEAT_ONLY_RE.split(artist or "", maxsplit=1)[0].strip()
    if norm_text(stripped) in BAND_AMPERSAND_NORM or norm_text(stripped) in MUSICAL_ARTISTS_NORM:
        return stripped
    parts = [p.strip() for p in FEAT_SPLIT_RE.split(artist or "") if p.strip()]
    return parts[0] if parts else (artist or "").strip()


def artist_parts(artist: str) -> list[str]:
    """Return full artist + component names + known aliases for duo/band/typo-safe matching."""
    out: list[str] = []
    raw = (artist or "").strip()
    if raw:
        out.append(raw)
    na = norm_text(raw)
    for alias in ARTIST_ALIASES_NORM.get(na, []):
        out.append(alias)
    for p in DUO_SPLIT_RE.split(raw):
        ps = p.strip()
        if ps and len(norm_text(ps)) >= 3:
            out.append(ps)
            for alias in ARTIST_ALIASES_NORM.get(norm_text(ps), []):
                out.append(alias)
    # Deduplicate preserving order
    seen: set[str] = set()
    uniq: list[str] = []
    for x in out:
        nx = norm_text(x)
        if nx and nx not in seen:
            seen.add(nx)
            uniq.append(x)
    return uniq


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
    # Match compound spellings like "Les Play-Boys" vs "Les Playboys"
    if len(nt) >= 7 and nt.replace(" ", "") == nc.replace(" ", ""):
        return True
    if len(nt) >= 5 and (nt in nc or nc in nt):
        return True
    # Match known subtitle aliases like "Tout doucement" inside "Tout simplement (tout doucement)"
    if len(nt) >= 8 and nt in norm_text(cand_title):
        return True
    tt, ct = _tokens(nt), _tokens(nc)
    if not tt or not ct:
        return False
    inter = len(tt & ct)
    return (inter / len(tt) >= 0.80) and (inter / len(ct) >= 0.65)


def artists_overlap(target_artist: str, cand_artist: str) -> bool:
    nc = norm_text(cand_artist)
    if not nc:
        return False
    tc = _tokens(nc)
    for part in artist_parts(target_artist):
        na = norm_text(part)
        if not na:
            continue
        if na == nc or (len(na) >= 3 and na in nc) or (len(nc) >= 3 and nc in na):
            return True
        ta = _tokens(na)
        if ta and tc and (len(ta & tc) / min(len(ta), len(tc))) >= 0.66:
            return True
    return False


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
            lead_mentions_art = (
                _word_in_norm(pa, lead_before_cover)
                or _word_in_norm(artist, lead_before_cover)
                or _word_in_norm(artist, pt)
                or any(_word_in_norm(part, lead_before_cover) for part in artist_parts(artist) if len(norm_text(part)) >= 4)
            )
            is_musical_target = norm_text(artist) in MUSICAL_ARTISTS_NORM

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

            # Musicals credit individual cast singers in P175 while the page title/lead names the musical
            if (not p175_claims or is_musical_target) and lead_mentions_art and main_yr is not None:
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
    clean_years: list[int] = []
    all_years: list[int] = []
    for item in results:
        ia = str(item.get("artistName", ""))
        it = str(item.get("trackName", ""))
        ic_raw = str(item.get("collectionName", ""))
        ic = norm_text(ic_raw)
        if any(bad in f"{norm_text(ia)} {ic}" for bad in ("karaoke", "tribute", "made famous", "instrumental cover")):
            continue
        if not (artists_overlap(pa, ia) or artists_overlap(artist, ia)):
            continue
        if not titles_match(ct, it):
            continue
        if DEEZER_NON_STUDIO_RE.search(it) and not DEEZER_NON_STUDIO_RE.search(title):
            continue
        rd = str(item.get("releaseDate", ""))
        if len(rd) >= 4 and rd[:4].isdigit():
            yr = int(rd[:4])
            if 1920 <= yr <= 2027:
                all_years.append(yr)
                if not _is_reissue_album(ic_raw):
                    clean_years.append(yr)
    if clean_years:
        return min(clean_years)
    return min(all_years) if all_years else 0


_MB_LOCK = threading.Lock()
_MB_NEXT_TS = 0.0


MB_EXCLUDED_SEC_TYPES = {"Compilation", "Live", "Remix", "Demo", "Spokenword", "DJ-mix", "Audio drama"}


def fetch_musicbrainz_studio_info(artist: str, title: str) -> dict[str, Any] | None:
    """Strictly 1 req/s MusicBrainz studio release-group lookup (excludes compilations/lives/remixes/demos).

    Returns {'year': int, 'album': str, 'mbid': str, 'duration': int} (year=0 on miss, None on network error).
    """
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
    is_musical = norm_text(artist) in MUSICAL_ARTISTS_NORM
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

        studio_cands: list[tuple[int, int, str, str, int]] = []  # (year, prio, album, mbid, dur)
        fallback_cands: list[tuple[int, str, str, int]] = []
        for rec in recs:
            ac = "".join(
                (a.get("name", "") if isinstance(a, dict) else "") + (a.get("joinphrase", "") if isinstance(a, dict) else "")
                for a in rec.get("artist-credit", [])
            )
            rt = str(rec.get("title", ""))
            if not titles_match(ct, rt):
                continue
            if not (artists_overlap(pa, ac) or artists_overlap(artist, ac)):
                continue
            if DEEZER_NON_STUDIO_RE.search(rt) and not DEEZER_NON_STUDIO_RE.search(title):
                continue
            mbid = str(rec.get("id") or "")
            dur_ms = rec.get("length")
            dur = int(round(int(dur_ms) / 1000.0)) if isinstance(dur_ms, (int, float)) and dur_ms > 10_000 else 0

            matched_studio_rel = False
            for rel in rec.get("releases") or []:
                rg = rel.get("release-group") or {}
                ptype = str(rg.get("primary-type") or "")
                stypes = set(rg.get("secondary-types") or [])
                if ptype not in ("Album", "Single", "EP"):
                    continue
                if stypes & MB_EXCLUDED_SEC_TYPES:
                    continue
                if "Soundtrack" in stypes and not is_musical:
                    continue
                alb_title = str(rel.get("title") or rg.get("title") or "")
                if _is_reissue_album(alb_title):
                    continue
                rdate = str(rel.get("date") or "")
                if len(rdate) >= 4 and rdate[:4].isdigit():
                    yr = int(rdate[:4])
                    if 1920 <= yr <= 2027:
                        # Prefer Album over Single/EP on tie so we capture canonical studio album name
                        prio = 0 if ptype == "Album" else 1
                        studio_cands.append((yr, prio, alb_title, mbid, dur))
                        matched_studio_rel = True

            if not matched_studio_rel:
                frd = str(rec.get("first-release-date") or "")
                if len(frd) >= 4 and frd[:4].isdigit():
                    yr = int(frd[:4])
                    if 1920 <= yr <= 2027:
                        fallback_cands.append((yr, "", mbid, dur))

        if studio_cands:
            studio_cands.sort(key=lambda x: (x[0], x[1]))
            yr, _, alb, mbid, dur = studio_cands[0]
            return {"year": yr, "album": alb, "mbid": mbid, "duration": dur}
        if fallback_cands:
            fallback_cands.sort(key=lambda x: x[0])
            yr, alb, mbid, dur = fallback_cands[0]
            return {"year": yr, "album": alb, "mbid": mbid, "duration": dur}
        return {"year": 0, "album": "", "mbid": "", "duration": 0}
    return None


def fetch_musicbrainz_year(artist: str, title: str) -> int | None:
    """Strictly 1 req/s MusicBrainz studio recording year lookup (None on network err, 0 on miss)."""
    info = fetch_musicbrainz_studio_info(artist, title)
    if info is None:
        return None
    return int(info.get("year") or 0)


REISSUE_ALBUM_RE = re.compile(
    r"\b(?:best\s*of|compil|int[ée]grale|essentiel|greatest|gold|antholog|remaster|anniversaire|"
    r"hits|succ[èe]s|collection|live|tourn[ée]e|tour|le\s+film|meilleur|[2-6]0\s*ans|platinum|master\s*s[ée]rie|"
    r"r[ée]trospect|deluxe|collector|r[ée][ée]dition|enfoir[ée]s|plus\s+belles\s+chansons|"
    r"plus\s+grands|grandes\s+chansons|chansons\s+d['’]or|indispensables|incontournables|tubes|coffret|"
    r"album\s+de\s+sa\s+vie|\d+\s+titres|duos?\s+volatils|histoires\s+de|s[ée]lection|version\s+standard|"
    r"z[ée]nith|olympia|bercy|stade)\b",
    re.I,
)


def _is_reissue_album(album_title: str) -> bool:
    return bool(REISSUE_ALBUM_RE.search(album_title or ""))


def fetch_deezer_album_info(track_id: int) -> dict[str, Any] | None:
    """Return {'year', 'album', 'duration', 'isrc'} for a matched Deezer track ID (None on network error)."""
    if not track_id:
        return {"year": 0, "album": "", "duration": 0, "isrc": ""}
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
    return {
        "year": yr,
        "album": str(alb.get("title") or ""),
        "duration": int(payload.get("duration") or 0),
        "isrc": str(payload.get("isrc") or ""),
    }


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


def _valid_yr(y: int | None) -> int | None:
    return int(y) if isinstance(y, int) and 1920 <= y <= 2027 else None


def resolve_original_year_consensus(
    wiki_yr: int | None,
    mb_yr: int | None,
    dz_yr: int | None,
    dz_album: str,
    itunes_yr: int | None,
    fallback_yr: int | None = None,
    override_yr: int | None = None,
) -> dict[str, Any]:
    """Consensus multi-source year resolver (anti-blind-min, anti-reissue, explicit conflict flag).

    Returns {'year', 'source', 'confidence' ('high'|'medium'|'conflict'), 'evidence', 'reason'}.
    """
    ov = _valid_yr(override_yr)
    w = _valid_yr(wiki_yr)
    mb = _valid_yr(mb_yr)
    dz_raw = _valid_yr(dz_yr)
    dz_is_reissue = bool(dz_raw and _is_reissue_album(dz_album))
    dz = None if dz_is_reissue else dz_raw
    it = _valid_yr(itunes_yr)
    fb = _valid_yr(fallback_yr)

    evidence = {
        "override": ov,
        "wikidata": w,
        "musicbrainz": mb,
        "deezer": dz_raw,
        "deezer_reissue": dz_is_reissue,
        "deezer_album": dz_album or "",
        "itunes": it,
    }

    if ov is not None:
        return {"year": ov, "source": "override", "confidence": "high", "evidence": evidence, "reason": "manual_override"}

    # Independent clean votes (reissue Deezer dates excluded from voting!)
    votes: list[tuple[int, str]] = []
    for yr, name in ((w, "wikidata"), (mb, "musicbrainz"), (dz, "deezer"), (it, "itunes")):
        if yr is not None:
            votes.append((yr, name))

    if not votes:
        if dz_raw is not None:
            # Prefer an earlier existing catalog year over a much later Best-Of reissue date (still flagged conflict!)
            chosen = fb if (fb is not None and fb <= dz_raw - 3) else dz_raw
            return {
                "year": chosen,
                "source": "deezer_reissue",
                "confidence": "conflict",
                "evidence": evidence,
                "reason": f"only_reissue_album ({dz_album})",
            }
        return {
            "year": fb,
            "source": "fallback" if fb else "missing",
            "confidence": "conflict",
            "evidence": evidence,
            "reason": "no_clean_source",
        }

    # Find clusters of >= 2 independent sources within <= 2 years (prefer largest, then earliest)
    votes_sorted = sorted(votes, key=lambda x: x[0])
    best_cluster: list[tuple[int, str]] = []
    for i in range(len(votes_sorted)):
        cl = [v for v in votes_sorted if votes_sorted[i][0] <= v[0] <= votes_sorted[i][0] + 2]
        if len(cl) >= 2:
            if len(cl) > len(best_cluster) or (len(cl) == len(best_cluster) and cl[0][0] < best_cluster[0][0]):
                best_cluster = cl

    if best_cluster:
        cl_srcs = [s for _, s in best_cluster]
        # Prefer wikidata/musicbrainz inside a 1-2y cluster when single vs album differs, else earliest
        cl_yr = best_cluster[0][0]
        # Guard: if Wikidata is significantly earlier than a non-wiki streaming cluster (e.g. remaster), flag conflict!
        if w is not None and "wikidata" not in cl_srcs:
            if w < cl_yr - 2:
                return {
                    "year": w,
                    "source": "wikidata",
                    "confidence": "medium" if mb is None else "conflict",
                    "evidence": evidence,
                    "reason": f"wiki={w} earlier than {'+'.join(cl_srcs)}={cl_yr}",
                }
            return {
                "year": cl_yr,
                "source": "consensus:" + "+".join(cl_srcs),
                "confidence": "conflict",
                "evidence": evidence,
                "reason": f"wiki={w} vs {'+'.join(cl_srcs)}={cl_yr}",
            }
        return {
            "year": cl_yr,
            "source": "consensus:" + "+".join(cl_srcs),
            "confidence": "high",
            "evidence": evidence,
            "reason": "multi_source_agreement",
        }

    # No >=2 cluster within 2 years
    if len(votes) == 1:
        yr, src = votes[0]
        # Guard: never let a solitary Deezer date silently push a track forward past an earlier known year (digital reissue lag!)
        if src == "deezer" and fb is not None and yr >= fb + 3:
            return {
                "year": fb,
                "source": "fallback_guarded_vs_deezer",
                "confidence": "conflict",
                "evidence": evidence,
                "reason": f"deezer={yr}_much_later_than_existing={fb}",
            }
        conf = "high" if src == "wikidata" else "medium"
        return {"year": yr, "source": src, "confidence": conf, "evidence": evidence, "reason": f"single_source:{src}"}

    # Multiple clean sources disagree by > 2 years!
    if w is not None:
        # Streaming catalogs (Deezer/iTunes) frequently carry a later reissue date while Wikidata is exact.
        if mb is None and all(y > w for y, s in votes if s != "wikidata"):
            return {
                "year": w,
                "source": "wikidata",
                "confidence": "medium",
                "evidence": evidence,
                "reason": "wiki_earlier_than_streaming_only",
            }
        return {
            "year": w,
            "source": "wikidata",
            "confidence": "conflict",
            "evidence": evidence,
            "reason": "disagreement:" + ",".join(f"{s}={y}" for y, s in votes),
        }

    # Non-wiki sources disagree by > 2 years:
    # If Deezer is simply LATER than MusicBrainz or iTunes (classic digital-reissue lag), trust MB/iTunes cleanly!
    non_dz = [(y, s) for y, s in votes if s != "deezer"]
    if dz is not None and len(non_dz) == 1 and dz >= non_dz[0][0] + 3:
        return {
            "year": non_dz[0][0],
            "source": non_dz[0][1],
            "confidence": "medium",
            "evidence": evidence,
            "reason": f"streaming_reissue_lag:{non_dz[0][1]}={non_dz[0][0]}_vs_deezer={dz}",
        }

    # Genuine disagreement (e.g., MB vs iTunes, or Deezer earlier than MB): flag explicit conflict
    prio_map = {"musicbrainz": 0, "itunes": 1, "deezer": 2}
    chosen_yr, chosen_src = sorted(votes, key=lambda x: prio_map.get(x[1], 9))[0]
    return {
        "year": chosen_yr,
        "source": chosen_src,
        "confidence": "conflict",
        "evidence": evidence,
        "reason": "disagreement:" + ",".join(f"{s}={y}" for y, s in votes),
    }


def apply_album_coherence(master_tracks: list[dict[str, Any]]) -> int:
    """Enforce album-level year consistency ONLY across genuine studio albums (compilation-proof!).

    Invariant: on a genuine studio album (e.g. D'eux = 1995), at least 70% of verified tracks
    sit within ±1 year of the album's mode year (with >= 2 tracks at the mode). Compilations
    spanning multiple eras naturally fail this ratio and are skipped completely.
    """
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for t in master_tracks:
        alb_base = canonical_album_name(t.get("original_album") or "")
        if not alb_base or _is_reissue_album(alb_base):
            continue
        k = (norm_text(primary_artist(t.get("artist") or "")), norm_text(alb_base))
        if k[0] and k[1]:
            groups.setdefault(k, []).append(t)

    snapped = 0
    for (_, _), items in groups.items():
        if len(items) < 2:
            continue
        high_yrs = [
            int(t["year"]) for t in items
            if t.get("year") and t.get("year_confidence") == "high" and t.get("year_source") != "deezer_reissue"
        ]
        if len(high_yrs) < 2:
            continue
        counts = Counter(high_yrs)
        top_cnt = max(counts.values())
        if top_cnt < 2:
            continue
        anchor_yr = min(y for y, c in counts.items() if c == top_cnt)
        in_band = sum(1 for y in high_yrs if abs(y - anchor_yr) <= 1)
        if (in_band / len(high_yrs)) < 0.70:
            continue  # Compilation / Best-Of spanning multiple eras!

        alb_label = canonical_album_name(items[0].get("original_album") or "")
        for t in items:
            src = str(t.get("year_source") or "")
            if src == "override":
                continue
            cur_yr = t.get("year")
            if cur_yr == anchor_yr:
                if t.get("year_confidence") != "high":
                    t["year_confidence"] = "high"
                    t["year_reason"] = f"album_verified:{alb_label}"
                continue
            # Snap reissue/unverified tracks, or minor ±2y outliers (e.g. Le ballet 1993 / J'irai où tu iras 1996 -> D'eux 1995)
            is_strong = t.get("year_confidence") == "high" and (src == "wikidata" or src.startswith("consensus:"))
            if not is_strong or (cur_yr is not None and abs(int(cur_yr) - anchor_yr) <= 2):
                if cur_yr is not None and src != "deezer_reissue" and (anchor_yr - int(cur_yr)) > 5:
                    continue
                t["year"] = anchor_yr
                t["decade"] = f"{(anchor_yr // 10) * 10}s"
                t["year_source"] = f"album_coherence:{alb_label}"
                t["year_confidence"] = "high"
                t["year_reason"] = f"snapped_from_{cur_yr}_to_album_{anchor_yr}"
                snapped += 1
    return snapped


def _load_year_sources_cache(path: Path) -> dict[str, Any]:
    if path.exists():
        try:
            d = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                for k in ("wiki_pages", "wd_entities", "wd_perf_labels", "wiki_infobox_years", "itunes", "musicbrainz", "mb_studio", "deezer_year"):
                    d.setdefault(k, {})
                return d
        except Exception:
            pass
    return {"wiki_pages": {}, "wd_entities": {}, "wd_perf_labels": {}, "wiki_infobox_years": {}, "itunes": {}, "musicbrainz": {}, "mb_studio": {}, "deezer_year": {}}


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
    """Query Deezer FR Search API (no key) and return highest-ranked studio match (None on network error)."""
    ov_key = f"{norm_text(artist)}||{norm_text(clean_title_for_search(title))}"
    if ov_key in DEEZER_SEARCH_OVERRIDES:
        artist, title = DEEZER_SEARCH_OVERRIDES[ov_key]
    pa, ct = clean_artist_and_title(artist, title)
    full_a = CHANNEL_SUFFIX_RE.sub("", (artist or "").strip()).strip() or pa
    is_musical = norm_text(full_a) in MUSICAL_ARTISTS_NORM
    title_wants_alt = bool(DEEZER_NON_STUDIO_RE.search(title or ""))

    # Build deduplicated query list: try full artist + aliases first before splitting duos/bands
    queries: list[str] = []
    for a_cand in [full_a, pa] + ARTIST_ALIASES_NORM.get(norm_text(full_a), []):
        if a_cand:
            queries.append(f'artist:"{a_cand}" track:"{ct}"')
    queries.append(f"{full_a} {ct}")
    if is_musical:
        queries.append(f'track:"{ct}" {full_a}')
        queries.append(f'"{ct}"')
    queries = list(dict.fromkeys(queries))

    best_studio: dict[str, Any] | None = None
    best_any: dict[str, Any] | None = None
    any_ok = False
    for q in queries:
        url = "https://api.deezer.com/search?" + urllib.parse.urlencode({"q": q, "limit": 15})
        payload = _deezer_get_json(url)
        if payload is None:
            continue
        any_ok = True
        for item in payload.get("data", []):
            cand_artist = (item.get("artist") or {}).get("name", "")
            cand_title = item.get("title", "")
            cand_album = (item.get("album") or {}).get("title", "")
            if not titles_match(ct, cand_title):
                continue
            art_ok = artists_overlap(pa, cand_artist) or artists_overlap(artist, cand_artist)
            # Musicals credit cast singers (e.g. Rod Janois / Sofia Essaïdi) while album carries the musical title
            if not art_ok and is_musical:
                art_ok = artists_overlap(full_a, cand_album) or _word_in_norm(full_a, cand_album)
            if not art_ok:
                continue
            rank = int(item.get("rank") or 0)
            is_non_studio = bool(DEEZER_NON_STUDIO_RE.search(cand_title)) and not title_wants_alt
            rec = {
                "track_id": int(item.get("id") or 0),
                "artist_id": int((item.get("artist") or {}).get("id") or 0),
                "rank": rank,
                "matched_title": cand_title,
                "matched_artist": cand_artist,
                "duration": int(item.get("duration") or 0),
                "album": cand_album,
            }
            if best_any is None or rank > best_any["rank"]:
                best_any = rec
            if not is_non_studio and (best_studio is None or rank > best_studio["rank"]):
                best_studio = rec
        if best_studio is not None:
            break
    if not any_ok:
        return None
    return best_studio or best_any or {}


def fetch_deezer_artist_info(artist_id: int) -> dict[str, Any] | None:
    """Fetch Deezer artist profile (nb_fan, name, nb_album) for artist notoriety tiering."""
    if not artist_id:
        return {"id": 0, "name": "", "nb_fan": 0, "nb_album": 0}
    payload = _deezer_get_json(f"https://api.deezer.com/artist/{artist_id}")
    if payload is None:
        return None
    return {
        "id": int(payload.get("id") or artist_id),
        "name": str(payload.get("name") or ""),
        "nb_fan": int(payload.get("nb_fan") or 0),
        "nb_album": int(payload.get("nb_album") or 0),
    }


def fetch_deezer_artist_top(artist_id: int, limit: int = 100) -> list[dict[str, Any]] | None:
    """Fetch top N studio tracks for a Deezer artist ID, deduplicated by clean title (None on network error)."""
    if not artist_id:
        return []
    url = f"https://api.deezer.com/artist/{artist_id}/top?limit={int(limit)}"
    payload = _deezer_get_json(url)
    if payload is None:
        return None

    dedup: list[dict[str, Any]] = []
    seen_titles: list[str] = []
    for item in payload.get("data", []):
        raw_t = item.get("title", "")
        if DEEZER_NON_STUDIO_RE.search(raw_t):
            continue
        ct = clean_title_for_search(raw_t)
        if any(titles_match(ct, prev) for prev in seen_titles):
            continue
        seen_titles.append(ct)
        dedup.append({
            "id": int(item.get("id") or 0),
            "title": raw_t,
            "rank": int(item.get("rank") or 0),
            "duration": int(item.get("duration") or 0),
            "album": str((item.get("album") or {}).get("title") or ""),
        })
    return dedup


def filter_francophone_top(
    top_list: list[dict[str, Any]],
    extra_fr_tracks: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Filter a bilingual artist's global Deezer top list down to Francophone tracks.

    Triggers ONLY when >35% of the artist's Top 20 tracks are clearly English (e.g. Céline Dion,
    Mika), so purely French artists keep Deezer's exact native ordering untouched.
    When bilingual, also merges any verified French tracks from `extra_fr_tracks` (ranked by
    `rank` desc) so French megahits absent from the global Top 100 still receive true FR ranks.
    """
    if not top_list:
        return [], False
    head = top_list[:20]
    en_count = sum(1 for item in head if is_likely_english_title(item.get("title", "")))
    is_bilingual = len(head) >= 5 and (en_count / len(head)) > 0.35
    if not is_bilingual:
        return top_list, False

    fr_items = [item for item in top_list if not is_likely_english_title(item.get("title", ""))]
    if extra_fr_tracks:
        merged = list(fr_items)
        for ex in extra_fr_tracks:
            et = ex.get("title", "")
            if not et or is_likely_english_title(et):
                continue
            eid = int(ex.get("id") or 0)
            if any((eid and it.get("id") == eid) or titles_match(et, it.get("title", "")) for it in merged):
                continue
            merged.append({
                "id": eid,
                "title": et,
                "rank": int(ex.get("rank") or 0),
                "duration": int(ex.get("duration") or 0),
                "album": str(ex.get("album") or ""),
            })
        merged.sort(key=lambda x: int(x.get("rank") or 0), reverse=True)
        return merged, True
    return fr_items, True


def match_artist_top_item(track_title: str, deezer_track_id: int, top_list: list[dict[str, Any]]) -> tuple[int | None, str | None, dict[str, Any] | None]:
    """Return (1-indexed rank position, tier key, matched top item) inside the artist's deduplicated Deezer Top.

    ponytail: takes min(api_order_pos, rank_desc_pos) so a recent-album promo push on Deezer's
    /artist/{id}/top never buries an artist's all-time signature classic (e.g. Lara Fabian 'Je t'aime'
    #8 API vs #2 by rank, Jacques Brel 'Ne me quitte pas' #4 vs #1), while keeping API top hits intact.
    """
    if not top_list:
        return None, None, None
    pos_api: int | None = None
    matched_item: dict[str, Any] | None = None
    for idx, item in enumerate(top_list, start=1):
        if (deezer_track_id and item.get("id") == deezer_track_id) or titles_match(track_title, item.get("title", "")):
            pos_api = idx
            matched_item = item
            break
    if pos_api is not None:
        pos = pos_api
        if matched_item and int(matched_item.get("rank") or 0) > 0:
            my_rk = int(matched_item["rank"])
            pos_rank = 1 + sum(1 for it in top_list if int(it.get("rank") or 0) > my_rk)
            pos = min(pos_api, pos_rank)
        if pos == 1:
            return 1, "top1", matched_item
        if pos <= 3:
            return pos, "top3", matched_item
        if pos <= 10:
            return pos, "top10", matched_item
        return pos, "deep", matched_item
    return None, ("deep" if len(top_list) >= 8 else None), None


def match_artist_top(track_title: str, deezer_track_id: int, top_list: list[dict[str, Any]]) -> tuple[int | None, str | None]:
    """Return (1-indexed rank position, tier key) inside the artist's deduplicated Deezer Top."""
    pos, tier, _ = match_artist_top_item(track_title, deezer_track_id, top_list)
    return pos, tier


def check_deezer_fr_territory() -> tuple[bool, str]:
    """Verify current IP receives Deezer France territory licensing (prevents foreign VPN from poisoning ranks)."""
    # Gilbert Montagné (8713) #1 'Les sunlights des tropiques' is ~880k in FR vs ~350k outside FR
    top = fetch_deezer_artist_top(8713, limit=5)
    if not top:
        return False, "deezer_unreachable"
    best_rk = max(int(x.get("rank") or 0) for x in top)
    if best_rk < 650_000:
        return False, f"non_fr_territory_detected (Gilbert Montagné max_rank={best_rk} < 650000 — VPN étranger actif ?)"
    return True, f"FR_OK (probe_rank={best_rk})"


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


def compute_absolute_tiers(tracks: list[dict[str, Any]]) -> None:
    """Assign epoch-calibrated ABSOLUTE `popularity_tier` & `popularity_pct` (1..100) in-place.

    Unlike relative percentiles, pruning obscure songs will never push remaining hits into 'pepite'.
    """
    for t in tracks:
        rk = t.get("deezer_rank")
        cert = t.get("snep_cert")
        if not (isinstance(rk, int) and rk > 0):
            if cert == "Diamant":
                t["popularity_tier"] = "hit"
                t["popularity_pct"] = 75
            elif cert == "Platine":
                t["popularity_tier"] = "hit"
                t["popularity_pct"] = 60
            elif cert == "Or":
                t["popularity_tier"] = "connu"
                t["popularity_pct"] = 40
            continue

        b = _decade_bucket(t.get("year"))
        connu_min, hit_min, culte_min = ABSOLUTE_DECADE_THRESHOLDS.get(b, ABSOLUTE_DECADE_THRESHOLDS["unknown"])
        if rk >= culte_min:
            tier = "culte"
            pct = 82 + int(round(18.0 * min(1.0, (rk - culte_min) / max(1, 980_000 - culte_min))))
        elif rk >= hit_min:
            tier = "hit"
            pct = 55 + int(round(26.0 * (rk - hit_min) / max(1, culte_min - hit_min)))
        elif rk >= connu_min:
            tier = "connu"
            pct = 25 + int(round(29.0 * (rk - connu_min) / max(1, hit_min - connu_min)))
        else:
            tier = "pepite"
            pct = max(1, int(round(24.0 * rk / max(1, connu_min))))

        # Official SNEP certification floors (prevents huge French hits from ever being tagged 'pepite')
        if cert == "Diamant":
            if rk >= (hit_min + culte_min) // 2:
                tier = "culte"
                pct = max(pct, 85)
            elif tier in ("pepite", "connu"):
                tier = "hit"
                pct = max(pct, 65)
        elif cert == "Platine" and tier in ("pepite", "connu"):
            tier = "hit"
            pct = max(pct, 58)
        elif cert == "Or" and tier == "pepite":
            tier = "connu"
            pct = max(pct, 35)

        t["popularity_tier"] = tier
        t["popularity_pct"] = max(1, min(100, pct))


def _load_cache(path: Path) -> dict[str, Any]:
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("deezer_tracks", {})
                data.setdefault("deezer_artists", {})
                data.setdefault("deezer_artists_100", {})
                data.setdefault("deezer_artist_info", {})
                data.setdefault("snep_artists", {})
                data.setdefault("snep_exact", {})
                return data
        except Exception:
            pass
    return {
        "deezer_tracks": {},
        "deezer_artists": {},
        "deezer_artists_100": {},
        "deezer_artist_info": {},
        "snep_artists": {},
        "snep_exact": {},
    }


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

    # Apply all enriched clues to catalog tracks (with Francophone top filtering for bilingual artists)
    dz_matched = 0
    art_matched = 0
    snep_matched = 0

    extra_by_aid: dict[str, list[dict[str, Any]]] = {}
    for t in tracks:
        ca, ct = clean_artist_and_title(t["artist"], t["title"])
        tk = f"{norm_text(ca)}||{norm_text(ct)}"
        dz = cache["deezer_tracks"].get(tk) or {}
        if dz.get("rank") and dz.get("artist_id"):
            extra_by_aid.setdefault(str(dz["artist_id"]), []).append({
                "id": int(dz.get("track_id") or 0),
                "title": ct,
                "rank": int(dz["rank"]),
            })

    fr_top_cache: dict[str, list[dict[str, Any]]] = {}
    for t in tracks:
        ca, ct = clean_artist_and_title(t["artist"], t["title"])
        tk = f"{norm_text(ca)}||{norm_text(ct)}"

        dz = cache["deezer_tracks"].get(tk) or {}
        if dz.get("rank"):
            rk = int(dz["rank"])
            dz_matched += 1
            aid = str(dz.get("artist_id") or "")
            if aid not in fr_top_cache:
                raw_top = cache["deezer_artists_100"].get(aid) or cache["deezer_artists"].get(aid, [])
                fr_top_cache[aid], _ = filter_francophone_top(raw_top, extra_by_aid.get(aid))
            pos, atier, top_it = match_artist_top_item(ct, int(dz.get("track_id") or 0), fr_top_cache[aid])
            if top_it and int(top_it.get("rank") or 0) > rk:
                rk = int(top_it["rank"])
            t["deezer_rank"] = rk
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

    compute_absolute_tiers(tracks)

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


def load_overrides(path: Path | None) -> dict[str, Any]:
    """Load data/overrides.json (pinned, excluded, years, audio) with normalized key sets."""
    out: dict[str, Any] = {
        "pinned": set(),
        "excluded": set(),
        "years": {},
        "audio": {},
        "raw": {},
    }
    if not path or not path.exists():
        return out
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return out
    if not isinstance(raw, dict):
        return out
    out["raw"] = raw

    def _add_keys(target: set[str], items: Any) -> None:
        if not isinstance(items, list):
            return
        for it in items:
            if isinstance(it, dict):
                a = str(it.get("artist") or "")
                t = str(it.get("title") or "")
                k = str(it.get("key") or "")
                if k and "||" in k:
                    ka, kt = k.split("||", 1)
                    target.add(f"{norm_text(ka)}||{norm_text(kt)}")
                    target.add(f"{norm_text(ka)}||{norm_text(clean_title_for_search(kt))}")
                if a and t:
                    target.add(f"{norm_text(a)}||{norm_text(t)}")
                    target.add(f"{norm_text(a)}||{norm_text(clean_title_for_search(t))}")
            elif isinstance(it, str) and "||" in it:
                ka, kt = it.split("||", 1)
                target.add(f"{norm_text(ka)}||{norm_text(kt)}")
                target.add(f"{norm_text(ka)}||{norm_text(clean_title_for_search(kt))}")

    _add_keys(out["pinned"], raw.get("pinned"))
    _add_keys(out["excluded"], raw.get("excluded"))
    if isinstance(raw.get("years"), dict):
        for k, v in raw["years"].items():
            if "||" in str(k) and isinstance(v, int) and 1920 <= v <= 2027:
                ka, kt = str(k).split("||", 1)
                out["years"][f"{norm_text(ka)}||{norm_text(kt)}"] = v
                out["years"][f"{norm_text(ka)}||{norm_text(clean_title_for_search(kt))}"] = v
    if isinstance(raw.get("audio"), dict):
        for k, v in raw["audio"].items():
            if "||" in str(k) and isinstance(v, str) and v.strip():
                ka, kt = str(k).split("||", 1)
                out["audio"][f"{norm_text(ka)}||{norm_text(kt)}"] = v.strip()
    return out


def _track_override_keys(artist: str, title: str) -> tuple[str, str]:
    na = norm_text(artist)
    return (f"{na}||{norm_text(title)}", f"{na}||{norm_text(clean_title_for_search(title))}")


def _is_duo_collab(artist: str) -> bool:
    na = norm_text(artist)
    if na in BAND_AMPERSAND_NORM or na in MUSICAL_ARTISTS_NORM:
        return False
    return bool(re.search(r"\s+(?:&|et|feat\.?|ft\.?|avec|with|x|,)\s+", artist or "", re.I))


def classify_artist_tier(
    artist: str,
    nb_fan: int,
    artist_tracks: list[dict[str, Any]],
    pinned_count: int = 0,
    solo_tiers: dict[str, str] | None = None,
) -> tuple[str, int]:
    """Classify an artist into ('icone' | 'majeur' | 'moyen') and return (tier, effective_fans).

    ponytail: uses Deezer nb_fan * pre-1985 heritage multiplier + catalog hits/SNEP certs + duo
    inheritance (ceiling: streaming fans under-represent 1950s-70s legends slightly; upgrade path:
    incorporate SNEP album certifications / French chart weeks).
    """
    na = norm_text(artist)
    if na in MUSICAL_ARTISTS_NORM:
        return "majeur", max(nb_fan, 200_000)

    yrs = [int(t["year"]) for t in artist_tracks if isinstance(t.get("year"), int) and t["year"] >= 1920]
    earliest_yr = min(yrs) if yrs else 2005
    if earliest_yr < 1970:
        mult = 3.5
    elif earliest_yr < 1985:
        mult = 2.2
    elif earliest_yr < 2000:
        mult = 1.4
    else:
        mult = 1.0
    eff_fans = int(round(max(0, nb_fan) * mult))

    strong_hits = sum(1 for t in artist_tracks if t.get("popularity_tier") in ("culte", "hit"))
    has_big_snep = any(t.get("snep_cert") in ("Diamant", "Platine") for t in artist_tracks)

    tier = "moyen"
    if (
        eff_fans >= 650_000
        or pinned_count >= 10
        or (earliest_yr < 1995 and strong_hits >= 4)
        or (nb_fan >= 300_000 and len(artist_tracks) >= 6)
    ):
        tier = "icone"
    elif eff_fans >= 120_000 or strong_hits >= 2 or has_big_snep:
        tier = "majeur"

    # One-off duo collaborations inherit max(tier(A), tier(B)) from solo artists in catalog
    if solo_tiers and _is_duo_collab(artist):
        tier_ord = {"moyen": 0, "majeur": 1, "icone": 2}
        best = tier_ord[tier]
        for part in DUO_SPLIT_RE.split(artist):
            pk = norm_text(part)
            if pk in solo_tiers:
                best = max(best, tier_ord[solo_tiers[pk]])
        tier = {0: "moyen", 1: "majeur", 2: "icone"}[best]
    return tier, eff_fans


SEASONAL_OR_TRIBUTE_TITLE_RE = re.compile(
    r"\b(?:no[eë]l|vive\s+le\s+vent|douce\s+nuit|jingle\s+bell|p[eè]re\s+no[eë]l|"
    r"la\s+m[eê]me\s+tribu|hymne\s+de\s+nos\s+campagnes\s+20\d\d|ah\s+les\s+crocodiles|"
    r"minor\s+swing|des\s+fleurs\s+x)\b",
    re.I,
)
TRIBUTE_ALBUM_RE = re.compile(
    r"\b(?:la\s+bande\s+[àa]\s+renaud|balavoine|g[ée]n[ée]ration\s+goldman|la\s+m[eê]me\s+tribu|"
    r"no[eë]l|christmas|les\s+enfoir[ée]s|frenchy|hommage|tribute)\b",
    re.I,
)


def decide_track_curation(
    track: dict[str, Any],
    artist_tier: str,
    is_pinned: bool,
    is_excluded: bool,
    top_len: int = 20,
    has_wiki_song: bool = False,
) -> tuple[str, str]:
    """Return ('active' | 'archived', reason) for a single track according to artist tier, FR rank, & Wiki notoriety."""
    if is_excluded:
        return "archived", "override_excluded"
    if is_pinned:
        return "active", "pinned"

    pop = track.get("popularity_tier")
    art_pos = track.get("artist_rank_pos")
    art_tier = track.get("artist_rank_tier")
    rk = track.get("deezer_rank") or 0
    cert = track.get("snep_cert")
    yr = track.get("year")
    is_musical = norm_text(track.get("artist") or "") in MUSICAL_ARTISTS_NORM
    incomplete_top = top_len < 8

    if artist_tier == "icone":
        if not rk and not cert and not is_musical and not has_wiki_song:
            return "archived", "icone_unranked"
        return "active", "icone_catalog"

    if artist_tier == "majeur":
        if pop in ("culte", "hit") or cert in ("Diamant", "Platine", "Or"):
            return "active", f"majeur_{pop or cert}"
        if isinstance(art_pos, int) and art_pos <= 10:
            if pop == "pepite" and not has_wiki_song and (not yr or yr >= 1985) and art_pos > 3:
                return "archived", f"majeur_pepite_pos{art_pos}"
            return "active", f"majeur_top{art_pos}"
        # Deezer /artist/{id}/top is broken/incomplete for many 1960s-2000s French labels (<8 entries)
        if incomplete_top and (pop == "connu" or has_wiki_song):
            return "active", "majeur_incomplete_top_classic"
        if has_wiki_song and isinstance(yr, int) and yr < 2005 and (pop in ("connu", "hit", "culte") or rk >= 180_000):
            return "active", "majeur_wiki_classic"
        if is_musical and not rk:
            return "active", "musical_unranked"
        return "archived", f"majeur_{art_tier or 'unranked'}_{pop or 'none'}"

    # artist_tier == "moyen" (minor / one-hit / indie artists): strict #1-#2 above notoriety floor
    if pop in ("culte", "hit") or cert in ("Diamant", "Platine"):
        if art_pos is None or (isinstance(art_pos, int) and art_pos <= 3) or has_wiki_song:
            return "active", f"moyen_big_{pop or cert}"
        if pop == "culte":
            return "active", "moyen_culte"
        return "archived", f"moyen_not_top3_pos{art_pos}"

    if isinstance(art_pos, int) and art_pos <= 2:
        if pop == "connu" or cert == "Or":
            return "active", f"moyen_top{art_pos}_connu"
        # Pre-1995 French heritage #1 classics (or Wiki-notable #1/#2 classics) despite modest streaming rank
        if isinstance(yr, int) and ((art_pos == 1 and yr < 1985 and rk >= 220_000) or (has_wiki_song and yr < 2000 and rk >= 200_000)):
            return "active", f"moyen_heritage_top{art_pos}_{yr}"
        return "archived", f"moyen_below_floor_pos{art_pos}_rk{rk}"

    # Broken/empty Deezer top (<8 songs) or pre-2000 French classics with their own Wikipedia song article
    if incomplete_top and pop == "connu" and (has_wiki_song or (isinstance(yr, int) and yr < 2000)):
        return "active", "moyen_incomplete_top_connu"
    if has_wiki_song and isinstance(yr, int) and yr < 2000 and (art_pos is None or art_pos <= 3) and (not rk or rk >= 200_000):
        return "active", f"moyen_wiki_classic_{yr}"
    if has_wiki_song and isinstance(yr, int) and yr < 2000 and pop == "connu" and (art_pos is None or art_pos <= 12):
        return "active", f"moyen_wiki_connu_{yr}"

    if not rk:
        return "archived", "moyen_unranked"
    return "archived", f"moyen_{art_tier or 'unranked'}_{pop or 'none'}"


def propose_missing_bangers(
    active_tracks: list[dict[str, Any]],
    all_tracks: list[dict[str, Any]],
    artist_tiers: dict[str, str],
    artist_top_fr: dict[str, list[dict[str, Any]]],
    artist_to_aid: dict[str, str],
    artist_canonical_name: dict[str, str],
    excluded_keys: set[str],
) -> list[dict[str, Any]]:
    """Find missing FR Top 10 (icone) / Top 5 (majeur) studio bangers (anti-duplicate, anti-tribute, anti-Christmas)."""
    existing_by_art: dict[str, list[str]] = {}
    all_existing_titles: set[str] = set()
    for t in all_tracks:
        nt = norm_text(clean_title_for_search(t.get("title") or ""))
        if nt:
            all_existing_titles.add(nt)
        for part in artist_parts(t.get("artist") or ""):
            existing_by_art.setdefault(norm_text(part), []).append(t.get("title") or "")

    art_years: dict[str, list[int]] = {}
    for t in active_tracks:
        if isinstance(t.get("year"), int):
            art_years.setdefault(norm_text(t["artist"]), []).append(t["year"])

    proposals: list[dict[str, Any]] = []
    seen_aid: set[str] = set()
    seen_prop_tids: set[int] = set()
    seen_prop_titles: set[str] = set()
    # Process icones before majeurs so duo tracks attach to the highest-tier artist
    ordered_artists = sorted(artist_tiers.items(), key=lambda kv: (0 if kv[1] == "icone" else 1, kv[0]))
    for na, tier in ordered_artists:
        if tier not in ("icone", "majeur"):
            continue
        if na in MUSICAL_ARTISTS_NORM or _is_duo_collab(artist_canonical_name.get(na, na)):
            continue
        aid = artist_to_aid.get(na, "")
        if not aid or aid in seen_aid:
            continue
        seen_aid.add(aid)
        top_fr = artist_top_fr.get(aid) or []
        if not top_fr:
            continue

        yrs = art_years.get(na) or []
        med_yr = sorted(yrs)[len(yrs) // 2] if yrs else 2000
        _, hit_min, culte_min = ABSOLUTE_DECADE_THRESHOLDS.get(_decade_bucket(med_yr), ABSOLUTE_DECADE_THRESHOLDS["unknown"])
        art_name = artist_canonical_name.get(na, na)
        known_titles = existing_by_art.get(na, [])

        max_pos = 10 if tier == "icone" else 5
        max_add = 5 if tier == "icone" else 3
        added_here = 0
        for pos, item in enumerate(top_fr[:max_pos], start=1):
            raw_title = str(item.get("title") or "").strip()
            raw_album = str(item.get("album") or "").strip()
            rk = int(item.get("rank") or 0)
            tid_dz = int(item.get("id") or 0)
            if not raw_title or DEEZER_NON_STUDIO_RE.search(raw_title) or is_likely_english_title(raw_title):
                continue
            if SEASONAL_OR_TRIBUTE_TITLE_RE.search(raw_title) or TRIBUTE_ALBUM_RE.search(raw_album):
                continue
            ct = clean_title_for_search(raw_title)
            nct = norm_text(ct)
            if not nct or nct in all_existing_titles or nct in seen_prop_titles:
                continue
            if tid_dz and tid_dz in seen_prop_tids:
                continue
            if any(titles_match(ct, prev) for prev in known_titles):
                continue
            k1, k2 = _track_override_keys(art_name, ct)
            if k1 in excluded_keys or k2 in excluded_keys:
                continue
            if tier == "icone":
                if rk < hit_min:
                    continue
            else:
                if not (rk >= culte_min or (pos <= 3 and rk >= hit_min)):
                    continue
            proposals.append({
                "artist": art_name,
                "artist_slug": slugify_artist(art_name),
                "title": ct,
                "artist_tier": tier,
                "artist_rank_pos": pos,
                "deezer_rank": rk,
                "deezer_track_id": tid_dz,
                "duration_sec": int(item.get("duration") or 0),
                "original_album": canonical_album_name(raw_album),
            })
            known_titles.append(ct)
            seen_prop_titles.add(nct)
            if tid_dz:
                seen_prop_tids.add(tid_dz)
            added_here += 1
            if added_here >= max_add:
                break

    proposals.sort(key=lambda x: (0 if x["artist_tier"] == "icone" else 1, -int(x["deezer_rank"])))
    return proposals


def sync_master_to_web(master_path: Path, data_dir: Path) -> dict[str, int]:
    """Sync canonical active metadata from data/catalog_master.json to web/data/catalog.json & meta.json (0 GPU)."""
    master = json.loads(master_path.read_text(encoding="utf-8"))
    active_by_id = {t["id"]: t for t in master.get("tracks", []) if t.get("status") == "active" and t.get("id")}
    cat_path = data_dir / "catalog.json"
    if not cat_path.exists():
        return {"catalog_updated": 0, "meta_updated": 0, "removed_from_catalog": 0}

    cat = json.loads(cat_path.read_text(encoding="utf-8"))
    old_tracks = cat.get("tracks", [])
    sync_fields = (
        "artist", "title", "year", "decade",
        "deezer_rank", "popularity_tier", "popularity_pct",
        "artist_rank_tier", "artist_rank_pos", "snep_cert",
    )

    kept_tracks: list[dict[str, Any]] = []
    meta_updated = 0
    for entry in old_tracks:
        tid = entry.get("id")
        if tid not in active_by_id:
            continue
        mt = active_by_id[tid]
        for f in sync_fields:
            if mt.get(f) is not None:
                entry[f] = mt[f]
            else:
                entry.pop(f, None)
        kept_tracks.append(entry)

        mp = data_dir / "tracks" / tid / "meta.json"
        if mp.exists():
            try:
                m = json.loads(mp.read_text(encoding="utf-8"))
                me = m.get("entry")
                if isinstance(me, dict):
                    for f in sync_fields:
                        if mt.get(f) is not None:
                            me[f] = mt[f]
                        else:
                            me.pop(f, None)
                    tmp_m = mp.with_suffix(".json.tmp")
                    tmp_m.write_text(json.dumps(m, ensure_ascii=False, indent=2), encoding="utf-8")
                    os.replace(tmp_m, mp)
                    meta_updated += 1
            except Exception:
                pass

    kept_tracks.sort(key=lambda t: (str(t.get("artist", "")).lower(), str(t.get("title", "")).lower()))
    cat["tracks"] = kept_tracks
    cat["count"] = len(kept_tracks)
    cat["generated_at"] = datetime.now(timezone.utc).isoformat()
    tmp_cat = cat_path.with_suffix(".json.tmp")
    tmp_cat.write_text(json.dumps(cat, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp_cat, cat_path)
    return {
        "catalog_updated": len(kept_tracks),
        "meta_updated": meta_updated,
        "removed_from_catalog": len(old_tracks) - len(kept_tracks),
    }


def build_catalog_master(
    inputs_dir: Path,
    data_dir: Path,
    master_path: Path,
    overrides_path: Path,
    pop_cache_path: Path,
    year_cache_path: Path,
    workers: int = 6,
    skip_mb: bool = False,
    skip_snep: bool = False,
    refresh_deezer: bool = False,
) -> dict[str, Any]:
    """Catalog-First engine: resolve canonical years, FR artist ranks, absolute tiers, and curation plan."""
    from pipeline import file_fingerprint

    t0 = time.perf_counter()
    overrides = load_overrides(overrides_path)
    pop_cache = _load_cache(pop_cache_path)
    ycache = _load_year_sources_cache(year_cache_path)
    lock = threading.Lock()

    if refresh_deezer:
        fr_ok, fr_msg = check_deezer_fr_territory()
        if not fr_ok:
            raise RuntimeError(f"Abandon --refresh-deezer : {fr_msg}")
        print(f"[curate] Deezer FR territory guard passed: {fr_msg}", flush=True)

    # Load existing catalog.json for before/after year comparison
    old_by_id: dict[str, dict[str, Any]] = {}
    cat_path = data_dir / "catalog.json"
    if cat_path.exists():
        try:
            for e in json.loads(cat_path.read_text(encoding="utf-8")).get("tracks", []):
                old_by_id[e["id"]] = e
        except Exception:
            pass

    slug_to_artist, slug_to_titles = _load_input_json_map(inputs_dir)
    audio_files = sorted(
        (p for p in inputs_dir.rglob("*") if p.is_file() and p.suffix.lower() in AUDIO_EXTS),
        key=lambda p: str(p).lower(),
    )
    print(f"[curate] Scanning {len(audio_files)} audio files in {inputs_dir}...", flush=True)

    tracks: list[dict[str, Any]] = []
    for p in audio_files:
        tid = file_fingerprint(p)
        old = old_by_id.get(tid) or {}
        artist, title = clean_track_from_source(
            old.get("artist", ""), old.get("title", ""), p, inputs_dir, slug_to_artist, slug_to_titles
        )
        ym = YT_ID_RE.search(p.stem)
        yt_id = ym.group(1) if ym else ""
        rel = p.relative_to(inputs_dir).as_posix()
        tracks.append({
            "id": tid,
            "key": f"{norm_text(artist)}||{norm_text(title)}",
            "artist": artist,
            "artist_slug": slugify_artist(artist),
            "title": title,
            "old_year": old.get("year"),
            "audio_relpath": rel,
            "yt_id": yt_id,
        })

    # Stage 1: Deezer track lookup (refreshes misses, non-studio matches, or low-rank stale entries on --refresh-deezer)
    dz_todo = []
    for t in tracks:
        ca, ct = clean_artist_and_title(t["artist"], t["title"])
        k = f"{norm_text(ca)}||{norm_text(ct)}"
        cached = pop_cache["deezer_tracks"].get(k)
        bad_non_studio = (
            isinstance(cached, dict)
            and bool(cached.get("matched_title"))
            and bool(DEEZER_NON_STUDIO_RE.search(cached["matched_title"]))
            and not bool(DEEZER_NON_STUDIO_RE.search(t["title"]))
        )
        stale_low = refresh_deezer and isinstance(cached, dict) and int(cached.get("rank") or 0) < 680_000
        if cached is None or cached == {} or bad_non_studio or stale_low:
            dz_todo.append((k, t["artist"], ct))
    dz_todo = list({x[0]: x for x in dz_todo}.values())
    print(f"[curate] Stage 1/6 Deezer tracks (misses/non-studio/refresh): {len(dz_todo)} to fetch", flush=True)
    if dz_todo:
        done_n = 0

        def _work_dz(item: tuple[str, str, str]) -> tuple[str, dict[str, Any] | None]:
            k, a, ti = item
            return k, fetch_deezer_track(a, ti)

        with ThreadPoolExecutor(max_workers=min(3, workers)) as ex:
            for fut in as_completed([ex.submit(_work_dz, it) for it in dz_todo]):
                k, res = fut.result()
                with lock:
                    if res is not None:
                        prev = pop_cache["deezer_tracks"].get(k)
                        # Keep higher-ranked match when refreshing (never downgrade a valid hit on transient miss)
                        if res or not prev:
                            if not prev or int(res.get("rank") or 0) >= int(prev.get("rank") or 0) or (
                                prev.get("matched_title") and DEEZER_NON_STUDIO_RE.search(prev["matched_title"])
                            ):
                                pop_cache["deezer_tracks"][k] = res
                    done_n += 1
                    if done_n % 80 == 0:
                        _save_cache(pop_cache_path, pop_cache)
                        print(f"  [deezer-tracks] {done_n}/{len(dz_todo)} ({time.perf_counter()-t0:.0f}s)", flush=True)
        _save_cache(pop_cache_path, pop_cache)

    # Stage 2: Deezer artist info (nb_fan) + limit=100 top tracks (refreshes ALL active artists on --refresh-deezer)
    artist_ids = sorted({
        int(v["artist_id"])
        for t in tracks
        for v in [pop_cache["deezer_tracks"].get(f"{norm_text(clean_artist_and_title(t['artist'], t['title'])[0])}||{norm_text(clean_artist_and_title(t['artist'], t['title'])[1])}") or {}]
        if v.get("artist_id")
    })
    info_todo = [aid for aid in artist_ids if str(aid) not in pop_cache["deezer_artist_info"]]
    top100_todo = [
        aid for aid in artist_ids
        if refresh_deezer
        or (
            str(aid) not in pop_cache["deezer_artists_100"]
            and (str(aid) not in pop_cache["deezer_artists"] or len(pop_cache["deezer_artists"].get(str(aid)) or []) >= 45)
        )
    ]
    print(f"[curate] Stage 2/6 Deezer artist fans ({len(info_todo)}) + Top-100 ({len(top100_todo)})", flush=True)
    if info_todo:
        done_i = 0
        with ThreadPoolExecutor(max_workers=min(3, workers)) as ex:
            for fut in as_completed([ex.submit(lambda a: (str(a), fetch_deezer_artist_info(a)), aid) for aid in info_todo]):
                ak, res = fut.result()
                with lock:
                    if res is not None:
                        pop_cache["deezer_artist_info"][ak] = res
                    done_i += 1
                    if done_i % 100 == 0:
                        _save_cache(pop_cache_path, pop_cache)
                        print(f"  [artist-fans] {done_i}/{len(info_todo)} ({time.perf_counter()-t0:.0f}s)", flush=True)
        _save_cache(pop_cache_path, pop_cache)

    if top100_todo:
        done_t = 0
        with ThreadPoolExecutor(max_workers=min(3, workers)) as ex:
            for fut in as_completed([ex.submit(lambda a: (str(a), fetch_deezer_artist_top(a, limit=100)), aid) for aid in top100_todo]):
                ak, res = fut.result()
                with lock:
                    if res is not None:
                        pop_cache["deezer_artists_100"][ak] = res
                    done_t += 1
                    if done_t % 60 == 0:
                        _save_cache(pop_cache_path, pop_cache)
                        print(f"  [artist-top100] {done_t}/{len(top100_todo)} ({time.perf_counter()-t0:.0f}s)", flush=True)
        _save_cache(pop_cache_path, pop_cache)

    # Stage 3: Deezer track details (album, release_date, duration, isrc) for all matched tracks missing duration/album
    # First reuse duration/album already present inside top100 / deezer_tracks where possible
    top_by_tid: dict[int, dict[str, Any]] = {}
    for top_list in list(pop_cache["deezer_artists_100"].values()) + list(pop_cache["deezer_artists"].values()):
        for it in top_list or []:
            if it.get("id") and it.get("duration"):
                top_by_tid[int(it["id"])] = it

    dz_det_todo = []
    for t in tracks:
        ca, ct = clean_artist_and_title(t["artist"], t["title"])
        tk = f"{norm_text(ca)}||{norm_text(ct)}"
        yk = t["key"]
        dz = pop_cache["deezer_tracks"].get(tk) or {}
        tid = int(dz.get("track_id") or 0)
        if not tid:
            continue
        cur_det = ycache["deezer_year"].get(yk)
        has_dur = isinstance(cur_det, dict) and int(cur_det.get("duration") or 0) > 0
        has_alb = isinstance(cur_det, dict) and "album" in cur_det
        if not (has_dur and has_alb):
            dz_det_todo.append((yk, tid))
    dz_det_todo = list({x[0]: x for x in dz_det_todo}.values())
    print(f"[curate] Stage 3/6 Deezer track details (album/duration/ISRC): {len(dz_det_todo)} to fetch", flush=True)
    if dz_det_todo:
        done_d = 0
        with ThreadPoolExecutor(max_workers=min(3, workers)) as ex:
            for fut in as_completed([ex.submit(lambda it: (it[0], fetch_deezer_album_info(it[1])), x) for x in dz_det_todo]):
                yk, info = fut.result()
                with lock:
                    if info is not None:
                        ycache["deezer_year"][yk] = info
                    done_d += 1
                    if done_d % 150 == 0:
                        _save_cache(year_cache_path, ycache)
                        print(f"  [deezer-details] {done_d}/{len(dz_det_todo)} ({time.perf_counter()-t0:.0f}s)", flush=True)
        _save_cache(year_cache_path, ycache)

    # Stage 4: Wikipedia FR + Wikidata for any newly added tracks not yet in ycache["wiki_pages"]
    wiki_todo = [(t["key"], t["artist"], t["title"]) for t in tracks if t["key"] not in ycache["wiki_pages"]]
    wiki_todo = list({x[0]: x for x in wiki_todo}.values())
    if wiki_todo:
        print(f"[curate] Stage 4/6 Wikipedia FR search (new tracks): {len(wiki_todo)}", flush=True)
        with ThreadPoolExecutor(max_workers=min(6, workers)) as ex:
            for fut in as_completed([ex.submit(lambda it: (it[0], _wiki_search_pages(it[1], it[2])), x) for x in wiki_todo]):
                k, pages = fut.result()
                with lock:
                    if pages is not None:
                        ycache["wiki_pages"][k] = pages
        cand_qids = list(dict.fromkeys(
            p["qid"] for pages in ycache["wiki_pages"].values() for p in (pages or [])
            if p.get("qid") and p["qid"] not in ycache["wd_entities"]
        ))
        if cand_qids:
            for qid, ent in _fetch_wd_entities_batch(cand_qids).items():
                claims = ent.get("claims") or {}
                ycache["wd_entities"][qid] = {"claims": {pk: claims[pk] for pk in ("P31", "P577", "P571", "P175") if pk in claims}}
        perf_qids = list(dict.fromkeys(
            c["mainsnak"]["datavalue"]["value"]["id"]
            for ent in ycache["wd_entities"].values()
            for c in (ent.get("claims") or {}).get("P175", [])
            if "datavalue" in c.get("mainsnak", {}) and isinstance(c["mainsnak"]["datavalue"].get("value"), dict)
            and c["mainsnak"]["datavalue"]["value"].get("id") not in ycache["wd_perf_labels"]
        ))
        if perf_qids:
            for qid, ent in _fetch_wd_entities_batch(perf_qids).items():
                ycache["wd_perf_labels"][qid] = _wd_label(ent)
        _save_cache(year_cache_path, ycache)

    wiki_years: dict[str, int | None] = {}
    for t in tracks:
        k = t["key"]
        pages = ycache["wiki_pages"].get(k) or []
        wiki_years[k] = extract_wiki_original_year(
            t["artist"], t["title"], pages, ycache["wd_entities"], ycache["wd_perf_labels"], ycache["wiki_infobox_years"]
        )

    # Stage 5: Surgical MusicBrainz Studio Release-Group lookup on reissues / misses / disagreements
    artist_min_est: dict[str, int] = {}
    for t in tracks:
        k = t["key"]
        ak = norm_text(primary_artist(t["artist"]))
        dz_v = ycache["deezer_year"].get(k)
        dz_y = _dz_cached_year(dz_v)
        dz_a = dz_v.get("album", "") if isinstance(dz_v, dict) else ""
        for y in (wiki_years.get(k), None if _is_reissue_album(dz_a) else dz_y):
            if isinstance(y, int) and 1920 <= y <= 2027:
                if ak not in artist_min_est or y < artist_min_est[ak]:
                    artist_min_est[ak] = y

    mb_todo = []
    for t in tracks:
        k = t["key"]
        if k in ycache["mb_studio"]:
            continue
        w_y = wiki_years.get(k)
        dz_v = ycache["deezer_year"].get(k)
        dz_y = _dz_cached_year(dz_v)
        dz_a = dz_v.get("album", "") if isinstance(dz_v, dict) else ""
        dz_clean_y = None if _is_reissue_album(dz_a) else dz_y
        ak = norm_text(primary_artist(t["artist"]))
        a_min = artist_min_est.get(ak, 2027)
        need_mb = (
            (w_y is None and (not dz_clean_y or (dz_clean_y >= 1995 and a_min <= 1995)))
            or (w_y is not None and dz_clean_y is not None and abs(w_y - dz_clean_y) > 2)
        )
        if need_mb:
            mb_todo.append((k, t["artist"], t["title"]))
    mb_todo = list({x[0]: x for x in mb_todo}.values())
    if skip_mb:
        print(f"[curate] Stage 5/6 MusicBrainz Studio skipped (--skip-mb, {len(mb_todo)} deferred)", flush=True)
    else:
        print(f"[curate] Stage 5/6 MusicBrainz Studio Release-Group lookup: {len(mb_todo)} tracks (~{len(mb_todo)*1.4/60:.1f} min)", flush=True)
        consec_err = 0
        for idx, (k, a, ti) in enumerate(mb_todo, start=1):
            res = fetch_musicbrainz_studio_info(a, ti)
            if res is not None:
                ycache["mb_studio"][k] = res
                consec_err = 0
            else:
                consec_err += 1
                if consec_err >= 5:
                    print(f"  [mb-studio] 5 consecutive errors at {idx}/{len(mb_todo)} — circuit-breaker triggered.", flush=True)
                    break
            if idx % 25 == 0:
                _save_cache(year_cache_path, ycache)
                print(f"  [mb-studio] {idx}/{len(mb_todo)} ({time.perf_counter()-t0:.0f}s)", flush=True)
        _save_cache(year_cache_path, ycache)

    # Seed legacy iTunes year_cache.json as fallback vote
    legacy_yc_path = year_cache_path.parent / "year_cache.json"
    leg_yc: dict[str, Any] = {}
    if legacy_yc_path.exists():
        try:
            leg_yc = json.loads(legacy_yc_path.read_text(encoding="utf-8"))
        except Exception:
            leg_yc = {}

    # Stage 6: Assemble canonical metadata, consensus years, FR artist ranks, absolute tiers, & curation
    print("[curate] Stage 6/6 Computing consensus years, album coherence, FR ranks, & curation plan...", flush=True)

    # Pre-collect extra verified French tracks per Deezer artist_id for bilingual top ranking
    extra_by_aid: dict[str, list[dict[str, Any]]] = {}
    for t in tracks:
        ca, ct = clean_artist_and_title(t["artist"], t["title"])
        tk = f"{norm_text(ca)}||{norm_text(ct)}"
        dz = pop_cache["deezer_tracks"].get(tk) or {}
        if dz.get("rank") and dz.get("artist_id"):
            extra_by_aid.setdefault(str(dz["artist_id"]), []).append({
                "id": int(dz.get("track_id") or 0),
                "title": t["title"],
                "rank": int(dz["rank"]),
            })

    fr_top_by_aid: dict[str, list[dict[str, Any]]] = {}
    bilingual_aids: set[str] = set()
    for aid in artist_ids:
        said = str(aid)
        raw_top = pop_cache["deezer_artists_100"].get(said) or pop_cache["deezer_artists"].get(said, [])
        fr_top, is_bi = filter_francophone_top(raw_top, extra_by_aid.get(said))
        fr_top_by_aid[said] = fr_top
        if is_bi:
            bilingual_aids.add(said)

    for t in tracks:
        k = t["key"]
        ca, ct = clean_artist_and_title(t["artist"], t["title"])
        tk = f"{norm_text(ca)}||{norm_text(ct)}"
        dz = pop_cache["deezer_tracks"].get(tk) or {}
        dz_det = ycache["deezer_year"].get(k) if isinstance(ycache["deezer_year"].get(k), dict) else {}
        mb_st = ycache["mb_studio"].get(k) if isinstance(ycache["mb_studio"].get(k), dict) else {}
        mb_yr = int(mb_st.get("year") or 0) or (ycache["musicbrainz"].get(k) if isinstance(ycache["musicbrainz"].get(k), int) else 0) or None

        dz_alb = str(dz_det.get("album") or dz.get("album") or "")
        dz_yr = _dz_cached_year(dz_det)
        # Consult legacy iTunes year_cache when Wikidata is absent (shields against Deezer 2023/2026 digital reissue dates)
        it_yr = ycache["itunes"].get(k) or None
        if not it_yr and not wiki_years.get(k) and k in leg_yc:
            lv = leg_yc[k]
            ly = lv if isinstance(lv, int) else (lv.get("year") if isinstance(lv, dict) else None)
            if isinstance(ly, int) and 1920 <= ly <= 2027:
                it_yr = ly

        k1, k2 = _track_override_keys(t["artist"], t["title"])
        ov_yr = overrides["years"].get(k1) or overrides["years"].get(k2)
        yr_res = resolve_original_year_consensus(
            wiki_yr=wiki_years.get(k),
            mb_yr=mb_yr,
            dz_yr=dz_yr,
            dz_album=dz_alb,
            itunes_yr=it_yr,
            fallback_yr=t.get("old_year"),
            override_yr=ov_yr,
        )

        # Canonical studio album name (prefer MB studio album, else stripped non-reissue Deezer album)
        mb_alb = str(mb_st.get("album") or "")
        base_dz_alb = canonical_album_name(dz_alb)
        orig_album = mb_alb if (mb_alb and not _is_reissue_album(mb_alb)) else (base_dz_alb if (base_dz_alb and not _is_reissue_album(base_dz_alb)) else "")

        tid_dz = int(dz.get("track_id") or 0)
        aid_dz = int(dz.get("artist_id") or 0)
        dur = int(dz_det.get("duration") or dz.get("duration") or (top_by_tid.get(tid_dz) or {}).get("duration") or mb_st.get("duration") or 0)

        t["year"] = yr_res["year"]
        t["decade"] = f"{(int(yr_res['year']) // 10) * 10}s" if yr_res["year"] else None
        t["year_source"] = yr_res["source"]
        t["year_confidence"] = yr_res["confidence"]
        t["year_reason"] = yr_res["reason"]
        t["year_evidence"] = yr_res["evidence"]
        t["original_album"] = orig_album
        t["duration_sec"] = dur or None
        t["isrc"] = str(dz_det.get("isrc") or "") or None
        t["mbid"] = str(mb_st.get("mbid") or "") or None
        t["deezer_track_id"] = tid_dz or None
        t["deezer_artist_id"] = aid_dz or None
        dz_rk = int(dz["rank"]) if dz.get("rank") else 0

        if aid_dz:
            pos, atier, top_it = match_artist_top_item(t["title"], tid_dz, fr_top_by_aid.get(str(aid_dz), []))
            # Always adopt the artist-top track rank when higher than a compilation search hit!
            if top_it and int(top_it.get("rank") or 0) > dz_rk:
                dz_rk = int(top_it["rank"])
                if top_it.get("id"):
                    t["deezer_track_id"] = int(top_it["id"])
                if not t["duration_sec"] and top_it.get("duration"):
                    t["duration_sec"] = int(top_it["duration"])
            t["artist_rank_pos"] = pos
            t["artist_rank_tier"] = atier
        else:
            t["artist_rank_pos"] = None
            t["artist_rank_tier"] = None
        t["deezer_rank"] = dz_rk or None

        # SNEP certification from cache
        if not skip_snep:
            best_a = dz.get("matched_artist") or ca
            pk = norm_text(best_a)
            s_entry = pop_cache["snep_artists"].get(pk) or {}
            cert = best_snep_cert_from_list(ct, s_entry.get("certs", []))
            if not cert and s_entry.get("truncated"):
                cert = pop_cache["snep_exact"].get(f"{pk}||{norm_text(ct)}")
            t["snep_cert"] = cert
        else:
            t["snep_cert"] = None

    # Album-level year coherence pass (snaps D'eux 1993/2009/1996 -> 1995, etc.)
    album_snapped = apply_album_coherence(tracks)

    # Career-outlier sanity guard: flag isolated homonym matches >10y earlier than artist's 2nd earliest track
    by_art_all: dict[str, list[dict[str, Any]]] = {}
    for t in tracks:
        by_art_all.setdefault(norm_text(t["artist"]), []).append(t)
    career_flagged = 0
    for na, group in by_art_all.items():
        if len(group) < 4:
            continue
        yrs = sorted(int(x["year"]) for x in group if isinstance(x.get("year"), int))
        if len(yrs) >= 4 and (yrs[1] - yrs[0]) >= 12:
            for x in group:
                if x.get("year") == yrs[0] and x.get("year_source") != "override" and x.get("year_confidence") != "high":
                    x["year_confidence"] = "conflict"
                    x["year_reason"] = f"career_outlier:{yrs[0]}_vs_next_{yrs[1]}"
                    career_flagged += 1

    # Epoch-calibrated absolute popularity tiers
    compute_absolute_tiers(tracks)

    # Classify artists (pass 1: solo/bands; pass 2: duos inherit max solo tier)
    artist_fans: dict[str, int] = {}
    artist_to_aid: dict[str, str] = {}
    artist_canon_name: dict[str, str] = {}
    for na, group in by_art_all.items():
        artist_canon_name[na] = group[0]["artist"]
        aid_counts = Counter(str(x["deezer_artist_id"]) for x in group if x.get("deezer_artist_id"))
        best_aid = aid_counts.most_common(1)[0][0] if aid_counts else ""
        artist_to_aid[na] = best_aid
        info = pop_cache["deezer_artist_info"].get(best_aid) or {}
        artist_fans[na] = int(info.get("nb_fan") or 0)

    artist_tiers: dict[str, str] = {}
    artist_eff_fans: dict[str, int] = {}
    for na, group in by_art_all.items():
        if _is_duo_collab(artist_canon_name[na]):
            continue
        p_cnt = sum(1 for x in group if any(k in overrides["pinned"] for k in _track_override_keys(x["artist"], x["title"])))
        tier, ef = classify_artist_tier(artist_canon_name[na], artist_fans[na], group, pinned_count=p_cnt)
        artist_tiers[na] = tier
        artist_eff_fans[na] = ef
    for na, group in by_art_all.items():
        if na in artist_tiers:
            continue
        p_cnt = sum(1 for x in group if any(k in overrides["pinned"] for k in _track_override_keys(x["artist"], x["title"])))
        tier, ef = classify_artist_tier(artist_canon_name[na], artist_fans[na], group, pinned_count=p_cnt, solo_tiers=artist_tiers)
        artist_tiers[na] = tier
        artist_eff_fans[na] = ef

    # Apply per-track curation rules + per-artist caps (never archives pinned tracks)
    for na, group in by_art_all.items():
        tier = artist_tiers[na]
        aid = artist_to_aid.get(na, "")
        top_len = len(fr_top_by_aid.get(aid) or []) if aid else 0
        for t in group:
            k1, k2 = _track_override_keys(t["artist"], t["title"])
            is_pin = k1 in overrides["pinned"] or k2 in overrides["pinned"]
            is_exc = k1 in overrides["excluded"] or k2 in overrides["excluded"]
            has_wiki = wiki_years.get(t["key"]) is not None
            st, reason = decide_track_curation(t, tier, is_pin, is_exc, top_len=top_len, has_wiki_song=has_wiki)
            t["pinned"] = is_pin
            t["artist_tier"] = tier
            t["artist_fans"] = artist_fans[na]
            t["has_wiki_song"] = has_wiki
            t["status"] = st
            t["curation_reason"] = reason

        # Enforce soft per-artist quota on unpinned active tracks (icone: 30, majeur: 12, moyen: 2)
        quota = {"icone": 30, "majeur": 12, "moyen": 2}[tier]
        active_here = [t for t in group if t["status"] == "active"]
        if len(active_here) > quota:
            pinned_here = [t for t in active_here if t["pinned"]]
            unpinned_here = [t for t in active_here if not t["pinned"]]
            unpinned_here.sort(key=lambda x: (
                0 if x.get("popularity_tier") == "culte" else (1 if x.get("popularity_tier") == "hit" else 2),
                x.get("artist_rank_pos") or 999,
                -(x.get("deezer_rank") or 0),
            ))
            keep_slots = max(0, quota - len(pinned_here))
            for extra in unpinned_here[keep_slots:]:
                # Never drop a genuine 'culte' track from a majeur/icone just for quota
                if tier in ("icone", "majeur") and extra.get("popularity_tier") == "culte":
                    continue
                extra["status"] = "archived"
                extra["curation_reason"] = f"{tier}_over_quota_{quota}"

    active_tracks = [t for t in tracks if t["status"] == "active"]
    archived_tracks = [t for t in tracks if t["status"] == "archived"]
    proposals = propose_missing_bangers(
        active_tracks, tracks, artist_tiers, fr_top_by_aid, artist_to_aid, artist_canon_name, overrides["excluded"]
    )

    # Collect active year conflicts
    conflicts = [t for t in active_tracks if t.get("year_confidence") == "conflict"]
    conflicts.sort(key=lambda x: (x["artist"].lower(), x["title"].lower()))

    # Write data/year_conflicts.csv & .json
    master_path.parent.mkdir(parents=True, exist_ok=True)
    conflicts_csv = master_path.parent / "year_conflicts.csv"
    conflicts_json = master_path.parent / "year_conflicts.json"
    with conflicts_csv.open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.writer(fh, delimiter=";")
        w.writerow(["key", "artist", "title", "proposed_year", "old_year", "wikidata", "musicbrainz", "deezer", "deezer_album", "itunes", "reason"])
        for c in conflicts:
            ev = c.get("year_evidence") or {}
            w.writerow([
                c["key"], c["artist"], c["title"], c.get("year") or "", c.get("old_year") or "",
                ev.get("wikidata") or "", ev.get("musicbrainz") or "", ev.get("deezer") or "",
                ev.get("deezer_album") or "", ev.get("itunes") or "", c.get("year_reason") or "",
            ])
    conflicts_json.write_text(
        json.dumps(
            [
                {
                    "key": c["key"], "artist": c["artist"], "title": c["title"],
                    "proposed_year": c.get("year"), "old_year": c.get("old_year"),
                    "reason": c.get("year_reason"), "evidence": c.get("year_evidence"),
                }
                for c in conflicts
            ],
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    # Summary stats
    pop_counts = Counter(t.get("popularity_tier") or "none" for t in active_tracks)
    art_rank_counts = Counter(t.get("artist_rank_tier") or "none" for t in active_tracks)
    yr_conf_counts = Counter(t.get("year_confidence") or "none" for t in active_tracks)
    yr_changed = [t for t in active_tracks if t.get("old_year") is not None and t.get("year") != t.get("old_year")]
    summary = {
        "total_scanned": len(tracks),
        "active": len(active_tracks),
        "archived": len(archived_tracks),
        "pinned_active": sum(1 for t in active_tracks if t["pinned"]),
        "proposed_additions": len(proposals),
        "artist_tiers": dict(Counter(artist_tiers.values())),
        "bilingual_artists_filtered": len(bilingual_aids),
        "popularity_tiers_active": dict(pop_counts),
        "artist_rank_tiers_active": dict(art_rank_counts),
        "year_confidence_active": dict(yr_conf_counts),
        "years_changed_active": len(yr_changed),
        "album_coherence_snapped": album_snapped,
        "career_outliers_flagged": career_flagged,
        "conflicts_active": len(conflicts),
        "elapsed_sec": round(time.perf_counter() - t0, 1),
    }

    # Write canonical data/catalog_master.json atomically
    master_payload = {
        "version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "summary": summary,
        "tracks": sorted(tracks, key=lambda x: (x["artist"].lower(), x["title"].lower())),
        "proposed_additions": proposals,
    }
    tmp_m = master_path.with_suffix(".json.tmp")
    tmp_m.write_text(json.dumps(master_payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp_m, master_path)

    # Write human-readable data/curation_report.md
    report_path = master_path.parent / "curation_report.md"
    lines: list[str] = [
        "# Rapport de Curation & Fiabilisation — Bandle FR (Dry-Run)",
        "",
        f"- **Morceaux scannés (`inputs/`)** : {summary['total_scanned']}",
        f"- **Actifs conservés** : **{summary['active']}** (dont {summary['pinned_active']} `pinned` protégés)",
        f"- **Proposés à l'archivage (`inputs_archived/`)** : **{summary['archived']}**",
        f"- **Bangers manquants proposés à l'ajout** : **{summary['proposed_additions']}**",
        f"- **Artistes classés** : {summary['artist_tiers']} (dont {summary['bilingual_artists_filtered']} artistes bilingues filtrés FR)",
        f"- **Tiers popularité (actifs, absolus)** : {summary['popularity_tiers_active']}",
        f"- **Rangs artiste FR (actifs)** : {summary['artist_rank_tiers_active']}",
        f"- **Confiance années (actifs)** : {summary['year_confidence_active']} | **{summary['years_changed_active']}** années corrigées | **{summary['album_coherence_snapped']}** recalées par cohérence d'album",
        f"- **Conflits d'années à arbitrer** : **{summary['conflicts_active']}** (voir `data/year_conflicts.csv`)",
        "",
        "## 1. Exemples de corrections d'années (top 40)",
        "| Artiste | Titre | Avant | Après | Source | Confiance |",
        "|---|---|---:|---:|---|---|",
    ]
    for t in sorted(yr_changed, key=lambda x: -abs((x.get("year") or 0) - (x.get("old_year") or 0)))[:40]:
        lines.append(f"| {t['artist']} | {t['title']} | {t.get('old_year')} | **{t.get('year')}** | {t.get('year_source')} | {t.get('year_confidence')} |")

    lines += [
        "",
        f"## 2. Morceaux proposés à l'archivage ({len(archived_tracks)})",
        "| Artiste | Titre | Tier Artiste | Pop | Rang FR | Deezer Rank | Raison |",
        "|---|---|---|---|---:|---:|---|",
    ]
    for t in sorted(archived_tracks, key=lambda x: (x["artist_tier"], x["artist"].lower(), x["title"].lower())):
        lines.append(
            f"| {t['artist']} | {t['title']} | {t['artist_tier']} | {t.get('popularity_tier') or '-'} | "
            f"{t.get('artist_rank_pos') or '-'} | {t.get('deezer_rank') or 0} | `{t['curation_reason']}` |"
        )

    lines += [
        "",
        f"## 3. Bangers manquants proposés à l'ajout ({len(proposals)})",
        "| Artiste | Titre | Tier Artiste | Rang FR | Deezer Rank | Album |",
        "|---|---|---|---:|---:|---|",
    ]
    for p in proposals:
        lines.append(
            f"| {p['artist']} | {p['title']} | {p['artist_tier']} | #{p['artist_rank_pos']} | {p['deezer_rank']} | {p.get('original_album') or '-'} |"
        )

    lines += [
        "",
        f"## 4. Conflits d'années à arbitrer ({len(conflicts)})",
        "| Clé (`overrides.json`) | Proposé | Ancien | Wiki | MB | Deezer (album) | iTunes | Raison |",
        "|---|---:|---:|---:|---:|---|---:|---|",
    ]
    for c in conflicts[:80]:
        ev = c.get("year_evidence") or {}
        dz_s = f"{ev.get('deezer') or '-'} ({ev.get('deezer_album') or '-'})"
        lines.append(
            f"| `{c['key']}` | {c.get('year') or '-'} | {c.get('old_year') or '-'} | "
            f"{ev.get('wikidata') or '-'} | {ev.get('musicbrainz') or '-'} | {dz_s} | {ev.get('itunes') or '-'} | {c.get('year_reason') or ''} |"
        )
    report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"[curate] DONE in {summary['elapsed_sec']}s: {json.dumps(summary, ensure_ascii=False)}", flush=True)
    print(f"[curate] Master: {master_path} | Report: {report_path} | Conflicts: {conflicts_csv}", flush=True)
    return summary


def apply_curation(
    master_path: Path,
    inputs_dir: Path,
    archive_dir: Path,
    data_dir: Path,
    input_json_path: Path,
    include_proposed: bool = False,
) -> dict[str, Any]:
    """Reversibly archive pruned MP3s to inputs_archived/, update input.json, and sync web/data (0 GPU)."""
    master = json.loads(master_path.read_text(encoding="utf-8"))
    moved = 0
    missing_src = 0
    for t in master.get("tracks", []):
        if t.get("status") != "archived":
            continue
        rel = t.get("audio_relpath")
        if not rel:
            continue
        src = inputs_dir / rel
        if not src.exists():
            missing_src += 1
            continue
        dst = archive_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dst))
        moved += 1

    # Remove empty artist directories left behind in inputs/
    empty_dirs = 0
    for d in sorted((p for p in inputs_dir.rglob("*") if p.is_dir()), key=lambda p: len(p.parts), reverse=True):
        try:
            if not any(d.iterdir()):
                d.rmdir()
                empty_dirs += 1
        except OSError:
            pass

    # Rebuild artist-grouped input.json from active tracks (+ optional proposed bangers)
    grouped: dict[str, list[str]] = {}
    for t in master.get("tracks", []):
        if t.get("status") == "active":
            grouped.setdefault(t["artist"], []).append(t["title"])
    if include_proposed:
        for p in master.get("proposed_additions", []):
            lst = grouped.setdefault(p["artist"], [])
            if not any(titles_match(p["title"], prev) for prev in lst):
                lst.append(p["title"])
    sorted_grouped = {k: sorted(dict.fromkeys(v), key=str.lower) for k, v in sorted(grouped.items(), key=lambda kv: kv[0].lower())}
    tmp_ij = input_json_path.with_suffix(".json.tmp")
    tmp_ij.write_text(json.dumps(sorted_grouped, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp_ij, input_json_path)

    web_sync = sync_master_to_web(master_path, data_dir)
    res = {"archived_moved": moved, "missing_src": missing_src, "empty_dirs_removed": empty_dirs, **web_sync}
    print(f"[apply-curation] DONE: {json.dumps(res, ensure_ascii=False)}", flush=True)
    return res


def self_test() -> None:
    """Fast offline unit check for consensus years, FR top filtering, absolute tiers, curation & SNEP."""
    assert norm_text("Ma sœur a du cœur & Lætitia") == "ma soeur a du coeur laetitia"
    assert canonical_album_name("D'eux - Édition 15ème Anniversaire") == "D'eux"
    assert canonical_album_name("Positif (Remastered 2012)") == "Positif"
    assert artists_overlap("Émile & Images", "Images")
    assert artists_overlap("Bobby Lapointe", "Boby Lapointe")
    assert artists_overlap("Jean-Jacques Goldman", "Carole Fredericks")
    assert titles_match("Les Play-Boys", "Les Playboys")
    assert titles_match("Tout doucement", "Tout simplement (tout doucement)")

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

    # Bilingual FR artist top filtering (Céline Dion regression: English hits must not bury French classics!)
    celine_top = [
        {"id": 101, "title": "My Heart Will Go On", "rank": 995000},
        {"id": 102, "title": "The Power of Love", "rank": 980000},
        {"id": 103, "title": "Because You Loved Me", "rank": 975000},
        {"id": 104, "title": "All By Myself", "rank": 970000},
        {"id": 105, "title": "It's All Coming Back to Me Now", "rank": 965000},
        {"id": 106, "title": "I'm Alive", "rank": 960000},
        {"id": 107, "title": "Think Twice", "rank": 950000},
        {"id": 108, "title": "Pour que tu m'aimes encore", "rank": 966289},
        {"id": 109, "title": "Sous le vent", "rank": 953381},
    ]
    fr_top, is_bi = filter_francophone_top(celine_top, [{"id": 201, "title": "J'irai où tu iras", "rank": 992726}])
    assert is_bi is True, "Céline Dion must trigger bilingual filter"
    assert match_artist_top("J'irai où tu iras", 201, fr_top) == (1, "top1"), fr_top
    assert match_artist_top("Pour que tu m'aimes encore", 108, fr_top) == (2, "top3"), fr_top

    # Purely French artist top must stay untouched
    top = [
        {"id": 1, "title": "La groupie du pianiste (Remasterisé 2002)", "rank": 850000},
        {"id": 2, "title": "Le paradis blanc", "rank": 820000},
        {"id": 3, "title": "Quelques mots d'amour", "rank": 800000},
        {"id": 4, "title": "Chanter pour ceux qui sont loin de chez eux", "rank": 790000},
    ] + [{"id": i, "title": f"Chanson française {i}", "rank": 700000 - i * 1000} for i in range(5, 16)]
    fr_same, is_bi_fr = filter_francophone_top(top)
    assert is_bi_fr is False and len(fr_same) == len(top)
    assert match_artist_top("La groupie du pianiste", 0, top) == (1, "top1")
    pos_g, tier_g, it_g = match_artist_top_item("Les Sunlights des tropiques", 1224711712, [{"id": 1142341, "title": "Les sunlights des tropiques", "rank": 882493}])
    assert (pos_g, tier_g) == (1, "top1") and it_g and it_g["rank"] == 882493
    # Promo-push guard (Lara Fabian regression: 'Je t'aime' at #8 API but #2 by rank -> top3!)
    lara_top = [
        {"id": 1, "title": "Ta peine", "rank": 720398},
        {"id": 2, "title": "Tu Es Mon Autre", "rank": 769697},
        {"id": 3, "title": "Tout", "rank": 738603},
        {"id": 4, "title": "Je suis de toi", "rank": 581194},
        {"id": 5, "title": "Pas sans toi", "rank": 547422},
        {"id": 6, "title": "Je T'aime", "rank": 740794},
    ]
    assert match_artist_top("Je t'aime", 6, lara_top) == (2, "top3")
    assert match_artist_top("Quelques mots d'amour", 0, top) == (3, "top3")
    assert match_artist_top("Chanson française 8", 0, top) == (8, "top10")
    assert match_artist_top("Inconnu Rare", 0, top) == (None, "deep")

    # Epoch-calibrated ABSOLUTE tiers: pruning obscure songs must NOT push 1980s hits into 'pepite'
    abs_tracks = [
        {"id": "a1", "year": 1985, "deezer_rank": 790_000},  # culte
        {"id": "a2", "year": 1985, "deezer_rank": 680_000},  # hit
        {"id": "a3", "year": 1985, "deezer_rank": 510_000},  # connu
        {"id": "a4", "year": 2022, "deezer_rank": 490_000},  # pepite (<560k for 2020s)
        {"id": "a5", "year": 2016, "deezer_rank": 707_000, "snep_cert": "Diamant"},  # hit->hit/culte floor
        {"id": "a6", "year": 1965, "deezer_rank": 400_000},  # pre1970s connu (>=380k)
    ]
    compute_absolute_tiers(abs_tracks)
    ab = {x["id"]: x["popularity_tier"] for x in abs_tracks}
    assert ab["a1"] == "culte" and ab["a2"] == "hit" and ab["a3"] == "connu", ab
    assert ab["a4"] == "pepite" and ab["a5"] in ("hit", "culte") and ab["a6"] == "connu", ab

    # Consensus year voting + album coherence (Céline Dion D'eux regression!)
    r_conflict = resolve_original_year_consensus(None, 1987, None, "", 1998)
    assert r_conflict["confidence"] == "conflict", r_conflict
    r_dz_lag = resolve_original_year_consensus(None, 1986, 2006, "C'est la ouate", None)
    assert r_dz_lag["year"] == 1986 and r_dz_lag["confidence"] == "medium", r_dz_lag
    r_dz_guard = resolve_original_year_consensus(None, None, 2017, "Chanson des jumelles", None, fallback_yr=1967)
    assert r_dz_guard["year"] == 1967 and r_dz_guard["confidence"] == "conflict", r_dz_guard
    r_reissue = resolve_original_year_consensus(None, None, 2009, "D'eux - Édition 15ème Anniversaire", None)
    assert r_reissue["confidence"] == "conflict" and r_reissue["source"] == "deezer_reissue", r_reissue
    r_cons = resolve_original_year_consensus(1995, 1995, 2009, "D'eux - Édition 15ème Anniversaire", 1995)
    assert r_cons["year"] == 1995 and r_cons["confidence"] == "high", r_cons

    deux_tracks = [
        {"artist": "Céline Dion", "title": "Pour que tu m'aimes encore", "original_album": "D'eux", "year": 1995, "year_confidence": "high", "year_source": "consensus:wikidata+itunes"},
        {"artist": "Céline Dion", "title": "Destin", "original_album": "D'eux", "year": 1995, "year_confidence": "high", "year_source": "consensus:musicbrainz+itunes"},
        {"artist": "Céline Dion", "title": "Je sais pas", "original_album": "D'eux", "year": 1995, "year_confidence": "high", "year_source": "wikidata"},
        {"artist": "Céline Dion", "title": "J'irai où tu iras", "original_album": "D'eux", "year": 1996, "year_confidence": "high", "year_source": "wikidata"},
        {"artist": "Céline Dion", "title": "Le ballet", "original_album": "D'eux - Édition 15ème Anniversaire", "year": 1993, "year_confidence": "high", "year_source": "consensus:musicbrainz+itunes"},
        {"artist": "Céline Dion", "title": "Cherche encore", "original_album": "D'eux - Édition 15ème Anniversaire", "year": 2009, "year_confidence": "conflict", "year_source": "deezer_reissue"},
    ]
    assert apply_album_coherence(deux_tracks) == 3
    assert all(x["year"] == 1995 and x["year_confidence"] == "high" for x in deux_tracks), deux_tracks

    # Compilation-proof guard: a subtly-named Best-Of whose verified tracks span > 2 years must NEVER be snapped!
    comp_tracks = [
        {"artist": "Joe Dassin", "title": "Les Dalton", "original_album": "Joe Dassin Éternel", "year": 1967, "year_confidence": "high", "year_source": "wikidata"},
        {"artist": "Joe Dassin", "title": "L'Été indien", "original_album": "Joe Dassin Éternel", "year": 1975, "year_confidence": "high", "year_source": "wikidata"},
        {"artist": "Joe Dassin", "title": "À toi", "original_album": "Joe Dassin Éternel", "year": 1977, "year_confidence": "medium", "year_source": "musicbrainz"},
    ]
    assert apply_album_coherence(comp_tracks) == 0
    assert [x["year"] for x in comp_tracks] == [1967, 1975, 1977], comp_tracks

    # Curation rules: minor obscure single -> archived; heritage #1 -> kept; pinned -> NEVER archived!
    assert decide_track_curation({"artist": "Tim Dup", "popularity_tier": "pepite", "artist_rank_pos": None, "artist_rank_tier": "deep", "deezer_rank": 375_000, "year": 2018}, "moyen", False, False)[0] == "archived"
    assert decide_track_curation({"artist": "Hervé Vilard", "popularity_tier": "pepite", "artist_rank_pos": 1, "artist_rank_tier": "top1", "deezer_rank": 360_000, "year": 1965}, "moyen", False, False)[0] == "active"
    assert decide_track_curation({"artist": "Goldman", "popularity_tier": "pepite", "artist_rank_pos": None, "artist_rank_tier": "deep", "deezer_rank": 200_000, "year": 1982}, "moyen", True, False)[0] == "active"
    assert decide_track_curation({"artist": "Goldman", "popularity_tier": "pepite", "artist_rank_pos": None, "artist_rank_tier": "deep", "deezer_rank": 250_000, "year": 1982}, "icone", False, False)[0] == "active"

    # Legacy decade tiers test kept intact
    synth = (
        [{"id": f"70_{i}", "year": 1975, "deezer_rank": 100_000 + i * 25_000} for i in range(20)]
        + [{"id": f"20_{i}", "year": 2023, "deezer_rank": 600_000 + i * 20_000} for i in range(20)]
    )
    compute_decade_tiers(synth)
    by_id = {x["id"]: x for x in synth}
    assert by_id["70_19"]["popularity_tier"] == "culte" and by_id["20_0"]["popularity_tier"] == "pepite"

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

    # Wikidata cover-safe year extraction + musical title match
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
    assert extract_infobox_year("{{Infobox Musique (œuvre)\n| titre = Gens du pays\n| sorti = {{date|24|juin|1975|au Québec}}\n}}") == 1975
    assert _is_reissue_album("Mets donc tes plus belles chansons ensemble") is True
    assert resolve_original_year(1986, 1989, 1989, 1990, 1989) == (1986, "wikidata")
    print("OK — enrich_catalog self-test passed (consensus years + album coherence + FR bilingual top + absolute tiers + curation).")


def main() -> int:
    parser = argparse.ArgumentParser(description="Enrich & curate Bandle FR catalog (Catalog-First, zero GPU)")
    parser.add_argument("--data", type=Path, default=Path("web/data"), help="Dossier web/data contenant catalog.json")
    parser.add_argument("--inputs", type=Path, default=Path("inputs"), help="Dossier inputs/ pour scanner & nettoyer")
    parser.add_argument("--cache", type=Path, default=Path(".models/popularity_cache.json"), help="Cache JSON Deezer/SNEP")
    parser.add_argument("--year-cache", type=Path, default=Path(".models/year_sources_cache.json"), help="Cache JSON années multi-sources")
    parser.add_argument("--master", type=Path, default=Path("data/catalog_master.json"), help="Catalogue maître canonique JSON")
    parser.add_argument("--overrides", type=Path, default=Path("data/overrides.json"), help="Overrides manuels (pinned/excluded/years)")
    parser.add_argument("--archive-dir", type=Path, default=Path("inputs_archived"), help="Dossier d'archivage réversible des MP3 écartés")
    parser.add_argument("--input-json", type=Path, default=Path("input.json"), help="Fichier input.json à mettre à jour lors de --apply-curation")
    parser.add_argument("--curate", action="store_true", help="Construire data/catalog_master.json + rapport de curation + conflits d'années")
    parser.add_argument("--dry-run", action="store_true", help="Générer le rapport sans déplacer de fichiers ni modifier web/data")
    parser.add_argument("--apply-curation", action="store_true", help="Appliquer data/catalog_master.json (archiver MP3, MAJ input.json & web/data)")
    parser.add_argument("--include-proposed", action="store_true", help="Inclure les bangers proposés dans input.json lors de --apply-curation")
    parser.add_argument("--fix-metadata", action="store_true", help="Mode legacy : nettoyer artistes/titres et années dans web/data")
    parser.add_argument("--skip-mb", action="store_true", help="Ignorer les nouveaux appels MusicBrainz (utilise le cache MB existant)")
    parser.add_argument("--skip-snep", action="store_true", help="Ignorer l'étape SNEP")
    parser.add_argument("--refresh-deezer", action="store_true", help="Rafraîchir les tops artistes & titres Deezer depuis une IP FR (anti-cache VPN)")
    parser.add_argument("--workers", type=int, default=6, help="Concurrence réseau (défaut: 6)")
    parser.add_argument("--self-test", action="store_true", help="Exécuter les vérifications unitaires hors-ligne")
    args = parser.parse_args()
    if args.self_test:
        self_test()
        return 0
    if args.curate:
        build_catalog_master(
            inputs_dir=args.inputs,
            data_dir=args.data,
            master_path=args.master,
            overrides_path=args.overrides,
            pop_cache_path=args.cache,
            year_cache_path=args.year_cache,
            workers=args.workers,
            skip_mb=args.skip_mb,
            skip_snep=args.skip_snep,
            refresh_deezer=args.refresh_deezer,
        )
        if args.apply_curation and not args.dry_run:
            apply_curation(
                master_path=args.master,
                inputs_dir=args.inputs,
                archive_dir=args.archive_dir,
                data_dir=args.data,
                input_json_path=args.input_json,
                include_proposed=args.include_proposed,
            )
        return 0
    if args.apply_curation:
        if not args.master.exists():
            raise SystemExit(f"Erreur : {args.master} introuvable. Lance d'abord --curate --dry-run.")
        apply_curation(
            master_path=args.master,
            inputs_dir=args.inputs,
            archive_dir=args.archive_dir,
            data_dir=args.data,
            input_json_path=args.input_json,
            include_proposed=args.include_proposed,
        )
        return 0
    if args.fix_metadata:
        repair_metadata_and_years(args.data, args.inputs, args.year_cache, args.cache, workers=args.workers, skip_mb=args.skip_mb)
    enrich_catalog(args.data, args.cache, skip_snep=args.skip_snep, workers=min(4, args.workers))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
