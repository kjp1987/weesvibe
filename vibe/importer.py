"""Make WEESvibe playlists from outside lists: a Spotify or Deezer playlist link, an M3U / M3U8 / PLS
file (or URL), or a pasted list ("Artist - Title" per line, or CSV exported from Spotify/Exportify/
Soundiiz). Every song is matched to the WEES library — WEESvibe only ever plays licensed files from
the NAS — and anything not in the library is listed so WEES can add it.

A linked playlist (Spotify / Deezer / M3U URL) re-syncs every morning, so edits made in Spotify show
up at the venue the next day."""
import csv
import io
import json
import logging
import os
import re
import sqlite3
import urllib.parse
import urllib.request

from django.conf import settings
from django.utils import timezone

from . import core

log = logging.getLogger(__name__)
UA = "Mozilla/5.0 (compatible; WEESvibe/1.0)"


class ImportProblem(Exception):
    pass


def _get(url, timeout=20, headers=None):
    req = urllib.request.Request(url, headers={"User-Agent": UA, **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


# --- sources → [(artist, title, path_hint)] ---------------------------------------------------------

SPOTIFY_RE = re.compile(r"(?:open\.spotify\.com/(?:intl-[a-z]+/)?(?:embed/)?|spotify:)(playlist|album)[/:]([A-Za-z0-9]{22})")
DEEZER_RE = re.compile(r"deezer\.com/(?:[a-z]{2}/)?(playlist|album)/(\d+)")


def detect(text):
    t = (text or "").strip()
    if SPOTIFY_RE.search(t):
        return "spotify"
    if DEEZER_RE.search(t) or "deezer.page.link" in t or "link.deezer.com" in t:
        return "deezer"
    if re.match(r"https?://", t) and re.search(r"\.(m3u8?|pls)(\?|$)", t, re.I):
        return "m3u"
    if t.startswith("#EXTM3U") or "[playlist]" in t[:200].lower():
        return "m3u"
    return "text"


def _spotify_token():
    cid, sec = getattr(settings, "SPOTIFY_CLIENT_ID", ""), getattr(settings, "SPOTIFY_CLIENT_SECRET", "")
    if not (cid and sec):
        return None
    import base64
    req = urllib.request.Request("https://accounts.spotify.com/api/token", data=b"grant_type=client_credentials",
                                 headers={"Authorization": "Basic " + base64.b64encode(f"{cid}:{sec}".encode()).decode(),
                                          "Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read())["access_token"]


def from_spotify(url):
    m = SPOTIFY_RE.search(url)
    if not m:
        raise ImportProblem("That doesn't look like a Spotify playlist or album link.")
    kind, sid = m.groups()
    name, out = "", []
    tok = None
    try:
        tok = _spotify_token()
    except Exception as e:  # noqa: BLE001
        log.info("spotify token: %s", e)
    if tok:                                     # Web API: the whole playlist, any length
        try:
            h = {"Authorization": f"Bearer {tok}"}
            meta = json.loads(_get(f"https://api.spotify.com/v1/{kind}s/{sid}?fields=name", headers=h))
            name = meta.get("name", "")
            nxt = f"https://api.spotify.com/v1/{kind}s/{sid}/tracks?limit=100"
            while nxt and len(out) < 2000:
                d = json.loads(_get(nxt, headers=h))
                for it in d.get("items") or []:
                    tr = it.get("track") if kind == "playlist" else it
                    if tr and tr.get("name"):
                        out.append((", ".join(a["name"] for a in tr.get("artists") or []), tr["name"], ""))
                nxt = d.get("next")
            if out:
                return name, out
        except Exception as e:  # noqa: BLE001 — fall back to the public embed page
            log.info("spotify api %s: %s", sid, e)
    # No API keys (or the API refused): the public embed player lists the tracks.
    html = _get(f"https://open.spotify.com/embed/{kind}/{sid}").decode("utf-8", "replace")
    m = re.search(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', html, re.S)
    if not m:
        raise ImportProblem("Spotify didn't return the playlist — is it public?")
    data = json.loads(m.group(1))
    ent = (((data.get("props") or {}).get("pageProps") or {}).get("state") or {}).get("data", {}).get("entity") or {}
    name = ent.get("name") or ent.get("title") or ""
    for tr in ent.get("trackList") or []:
        out.append((tr.get("subtitle", "").replace(" ", " "), tr.get("title", ""), ""))
    if not out:
        raise ImportProblem("Couldn't read any songs from that Spotify link.")
    return name, out


def from_deezer(url):
    if "deezer.page.link" in url or "link.deezer.com" in url:      # share short-link → real URL
        req = urllib.request.Request(url, headers={"User-Agent": UA}, method="HEAD")
        with urllib.request.urlopen(req, timeout=15) as r:
            url = r.geturl()
    m = DEEZER_RE.search(url)
    if not m:
        raise ImportProblem("That doesn't look like a Deezer playlist link.")
    kind, did = m.groups()
    meta = json.loads(_get(f"https://api.deezer.com/{kind}/{did}"))
    if meta.get("error"):
        raise ImportProblem("Deezer couldn't find that playlist (is it public?).")
    out, nxt = [], f"https://api.deezer.com/{kind}/{did}/tracks?limit=100"
    while nxt and len(out) < 2000:
        d = json.loads(_get(nxt))
        out += [((t.get("artist") or {}).get("name", ""), t.get("title", ""), "") for t in d.get("data") or []]
        nxt = d.get("next")
    return meta.get("title", ""), out


def parse_m3u(text):
    """M3U/M3U8 (#EXTINF:dur,Artist - Title + path lines) or PLS."""
    out, info = [], None
    if "[playlist]" in text[:200].lower():
        titles, files = {}, {}
        for line in text.splitlines():
            m = re.match(r"(File|Title)(\d+)=(.*)", line.strip(), re.I)
            if m:
                (files if m.group(1).lower() == "file" else titles)[m.group(2)] = m.group(3).strip()
        for n in sorted(files, key=int):
            a, t = _split(titles.get(n) or _stem(files[n]))
            out.append((a, t, files[n]))
        return out
    for line in text.splitlines():
        line = line.strip().lstrip("﻿")
        if not line:
            continue
        if line.upper().startswith("#EXTINF"):
            info = line.split(",", 1)[1].strip() if "," in line else None
            continue
        if line.startswith("#"):
            continue
        a, t = _split(info or _stem(line))
        out.append((a, t, line))
        info = None
    return out


def from_m3u_url(url):
    return _stem(urllib.parse.urlparse(url).path), parse_m3u(_get(url).decode("utf-8", "replace"))


def parse_text(text):
    """Pasted lines ("Artist - Title", "Title by Artist", tab/CSV with artist + title columns)."""
    text = (text or "").strip()
    first = text.splitlines()[0].lower() if text else ""
    if "," in first and ("track name" in first or "title" in first) and "artist" in first:
        rows = list(csv.DictReader(io.StringIO(text)))
        def col(r, *names):
            for k in r:
                if k and k.strip().lower() in names:
                    return (r[k] or "").strip()
            return ""
        return [(col(r, "artist name(s)", "artist name", "artist", "artists"), col(r, "track name", "title", "name", "song"), "")
                for r in rows]
    out = []
    for line in text.splitlines():
        line = re.sub(r"^\s*\d+[.)]\s*", "", line).strip()       # "1. Artist - Title"
        if not line:
            continue
        if "\t" in line:
            a, t = line.split("\t", 1)
        elif re.search(r"\s+by\s+", line, re.I) and " - " not in line:
            t, a = re.split(r"\s+by\s+", line, maxsplit=1, flags=re.I)
        else:
            a, t = _split(line)
        out.append((a.strip(), t.strip(), ""))
    return out


def _stem(path):
    return os.path.splitext(os.path.basename(path.replace("\\", "/")))[0]


def _split(s):
    s = re.sub(r"^\s*\d{1,3}[\s._-]+", "", s or "")
    if " - " in s:
        a, t = s.split(" - ", 1)
        return a.strip(), t.strip()
    return "", s.strip()


def read_source(text=None, url=None, upload=None):
    """→ (kind, suggested name, [(artist, title, path)])."""
    if upload is not None:
        raw = upload.read(2_000_000).decode("utf-8-sig", "replace")
        if upload.name.lower().endswith((".m3u", ".m3u8", ".pls")):
            return "m3u", _stem(upload.name), parse_m3u(raw)
        return "text", _stem(upload.name), parse_text(raw)
    src = (url or text or "").strip()
    kind = detect(src)
    try:
        if kind == "spotify":
            name, rows = from_spotify(src)
        elif kind == "deezer":
            name, rows = from_deezer(src)
        elif kind == "m3u" and re.match(r"https?://", src):
            name, rows = from_m3u_url(src)
        elif kind == "m3u":
            name, rows = "", parse_m3u(src)
        else:
            name, rows = "", parse_text(src)
    except ImportProblem:
        raise
    except Exception as e:  # noqa: BLE001
        raise ImportProblem(f"Couldn't read that {kind} link: {e}")
    return kind, name, [r for r in rows if r[1]]


# --- match to the WEES library ---------------------------------------------------------------------

_FEAT = re.compile(r"\s*[\(\[]?\b(feat\.?|ft\.?|featuring|with)\b.*$", re.I)
_VARIANT = re.compile(r"\b(remix|mashup|mash up|bootleg|rework|re-?edit|flip|vip|transition|intro|outro|extended|"
                      r"club mix|dub|acoustic|live|cover|tribute|karaoke|instrumental|acapella|\bvs\.?\b|"
                      r"(?<!radio )edit|mix\b(?<!radio mix))", re.I)


def _variants(s):
    s = re.sub(r"\b(radio edit|radio mix|clean|dirty|explicit|original mix|hd|hq)\b", "", s or "", flags=re.I)
    return set(m.group(0).lower() for m in _VARIANT.finditer(s))


def _core_title(t):
    return core._norm(_FEAT.sub("", re.sub(r"\s+-\s+.*(remaster|version|edit|mix|live).*$", "", t or "", flags=re.I)))


def match(rows, kind="audio", clean_only=True):
    """Find each (artist, title, path) in the library. → (matched library rows, missing [(artist, title)])."""
    if not os.path.exists(core.LIBRARY_DB):
        raise ImportProblem("The music library isn't available on this server.")
    kind = "video" if kind == "video" else "audio"
    exts = core.VIDEO_EXTS if kind == "video" else core.AUDIO_EXTS
    found, missing, used = [], [], set()
    with sqlite3.connect(f"file:{core.LIBRARY_DB}?mode=ro", uri=True) as c:
        for artist, title, path in rows:
            best = None
            if path:                                     # M3U from the NAS: same file name
                fn = os.path.basename(path.replace("\\", "/"))
                for r in c.execute("SELECT rowid, path, artist, title, genre, year, bpm, duration, size, ext, filename "
                                   "FROM tracks WHERE filename = ? AND kind = ? LIMIT 5", (fn, kind)):
                    best = r
                    if path.replace("\\", "/").endswith(r[1].split("/Music-Videos/", 1)[-1][-60:]):
                        break
            if best is None:
                ct = _core_title(title)
                words = [w for w in ct.split() if len(w) > 1][:4] or ct.split()[:2]
                if not words:
                    missing.append((artist, title)); continue
                sql = ("SELECT rowid, path, artist, title, genre, year, bpm, duration, size, ext, filename FROM tracks "
                       "WHERE kind = ? AND " + " AND ".join("(title LIKE ? OR filename LIKE ?)" for _ in words) + " LIMIT 80")
                args = [kind] + [x for w in words for x in (f"%{w}%", f"%{w}%")]
                want_a = set(core._norm(re.split(r",|&| x | and ", artist or "")[0]).split())
                score_best = -1
                for r in c.execute(sql, args):
                    if (r[9] or "").lower() not in exts or (r[10] or "").startswith("._"):
                        continue
                    label = f"{r[2]} {r[3]} {r[10]}"
                    if core.SKIP_RE.search(label):
                        continue
                    dirty = core.is_dirty(label)
                    if clean_only and dirty:
                        continue
                    got_t = _core_title(r[3] or r[10])
                    got_a = set(core._norm(f"{r[2]} {r[10]}").split())
                    if want_a and not (want_a & got_a):
                        continue
                    s = (6 if got_t == ct else 2 if ct in got_t or got_t in ct else 0)
                    if s == 0:
                        continue
                    extra = _variants(f"{r[2]} {r[3]} {r[10]}") - _variants(f"{artist} {title}")
                    s -= 4 * len(extra)                  # a remix/mashup/edit when they asked for the original
                    s += 1 if core.CLEAN_RE.search(label) else 0
                    if want_a and want_a <= set(core._norm(r[2] or "").split()):
                        s += 1                           # artist tag is exactly them (not "X vs Y")
                    if s > score_best:
                        best, score_best = r, s
            if best is None or best[0] in used:
                if best is None:
                    missing.append((artist, title))
                continue
            used.add(best[0])
            found.append({"id": best[0], "path": best[1], "artist": best[2] or artist, "title": best[3] or title,
                          "genre": best[4] or "", "year": best[5] or None, "bpm": best[6] or None,
                          "duration": best[7] or 0, "size": best[8] or 0, "ext": best[9] or ""})
    return found, missing


def apply(playlist, kind, rows, source_url=""):
    """Match and (re)fill a playlist from an outside list. Pinned (hand-added) songs are kept."""
    from .models import PlaylistTrack
    found, missing = match(rows, playlist.kind, clean_only=True)
    pinned = list(playlist.items.filter(pinned=True).values_list("track_id", flat=True))
    playlist.items.filter(pinned=False).delete()
    pos = playlist.items.count()
    for i, r in enumerate(found):
        t = core.track_for(r)
        if t.pk in pinned:
            continue
        PlaylistTrack.objects.get_or_create(playlist=playlist, track=t, defaults={"position": pos + i})
    playlist.source_kind = kind
    if source_url:
        playlist.source_url = source_url
    playlist.source_total = len(rows)
    playlist.source_missing = [f"{a} - {t}".strip(" -") for a, t in missing][:500]
    playlist.last_synced = timezone.now()
    playlist.save()
    return len(found), len(missing)


def resync_linked(log_fn=None):
    """Morning job: re-read every linked playlist and refill it."""
    from .models import Playlist
    say = log_fn or log.info
    n = 0
    for pl in Playlist.objects.exclude(source_url="").filter(source_sync=True):
        try:
            kind, _, rows = read_source(url=pl.source_url)
            got, miss = apply(pl, kind, rows)
            say(f"linked '{pl.name}': {got} matched, {miss} not in library")
            n += 1
        except Exception as e:  # noqa: BLE001
            say(f"linked '{pl.name}' failed: {e}")
    return n
