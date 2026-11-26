"""Album / track art for the whole WEES library.

For every distinct artist + title in the library:
  1. look the song up online — Deezer first, then Apple iTunes (both free, no key) — and take the
     album cover (600 px);
  2. failing that, the cover embedded in the file's tags (ffmpeg pulls the attached picture);
  3. music videos with no cover get a frame from 30 s in as a thumbnail.
Each image is stored twice: 600 px (screens / now playing) and a 120 px thumbnail (lists), at
ART_DIR/<k[:2]>/<k>.jpg and <k>_t.jpg, where k = key(artist, title). art.db remembers what was tried,
so the job is resumable and misses are retried after 30 days.

Run: manage.py vibe_artwork [--limit N] [--hours H] — the morning job runs it with a time budget for
new songs; the first full run takes several hours (≈230k songs at ~8 lookups a second)."""
import hashlib
import io
import json
import logging
import os
import re
import sqlite3
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from django.conf import settings

from . import core

log = logging.getLogger(__name__)

ART_DIR = getattr(settings, "VIBE_ART_DIR", "/opt/wees-support/weesdj/data/art")
UA = "WEESvibe-artwork/1.0"
RETRY_DAYS = 30
BIG, THUMB = 600, 120

_JUNK_LEAD = re.compile(r"^\s*(\d{1,3}[\s._-]+)+(\d{1,3}\s+)?")            # "124-67 Dua Lipa", "01 - "
_BRACKETS = re.compile(r"\s*[\(\[][^)\]]*(clean|dirty|explicit|radio|edit|mix|version|remaster|official|video|"
                       r"lyrics?|hd|hq|4k|audio|intro|outro|extended|feat\.?|ft\.?)[^)\]]*[\)\]]", re.I)
_FEAT = re.compile(r"\s+(feat\.?|ft\.?|featuring|x|&|vs\.?)\s+.*$", re.I)


def clean_artist(a):
    a = _JUNK_LEAD.sub("", a or "").strip()
    return re.sub(r"\s+", " ", a)


def clean_title(t):
    t = _BRACKETS.sub("", t or "")
    t = re.sub(r"\.(mp3|mp4|m4a|flac|wav|m4v|webm)$", "", t, flags=re.I)
    return re.sub(r"\s+", " ", t).strip(" -_")


def key(artist, title):
    return hashlib.sha1(f"{core._norm(clean_artist(artist))}|{core._norm(clean_title(title))}".encode()).hexdigest()[:20]


def paths(k):
    d = os.path.join(ART_DIR, k[:2])
    return d, os.path.join(d, f"{k}.jpg"), os.path.join(d, f"{k}_t.jpg")


def has_art(k):
    return os.path.exists(paths(k)[2])


def art_db():
    os.makedirs(ART_DIR, exist_ok=True)
    c = sqlite3.connect(os.path.join(ART_DIR, "art.db"), timeout=30, check_same_thread=False)
    c.execute("CREATE TABLE IF NOT EXISTS art(k TEXT PRIMARY KEY, source TEXT, tried_at REAL, artist TEXT, title TEXT)")
    return c


# --- sources -------------------------------------------------------------------------------------

def _get(url, timeout=12):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


_rate_lock = threading.Lock()
_last = [0.0]


def _throttle(gap=0.12):              # ≈8 requests a second across all threads (Deezer allows 50 per 5 s)
    with _rate_lock:
        wait = _last[0] + gap - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        _last[0] = time.monotonic()


def _words(s):
    return set(core._norm(s).split())


def _match(want_artist, want_title, got_artist, got_title):
    """Loose check the online hit is the same song (shared words in artist AND title)."""
    wa, wt, ga, gt = _words(want_artist), _words(want_title), _words(got_artist), _words(got_title)
    if not wt or not gt:
        return False
    t_ok = len(wt & gt) / max(1, min(len(wt), len(gt))) >= 0.6
    a_ok = not wa or bool(wa & ga)
    return t_ok and a_ok


def from_deezer(artist, title):
    _throttle()
    q = f'artist:"{artist}" track:"{title}"' if artist else title
    d = json.loads(_get("https://api.deezer.com/search?" + urllib.parse.urlencode({"q": q, "limit": 5})))
    for hit in d.get("data") or []:
        if _match(artist, title, (hit.get("artist") or {}).get("name", ""), hit.get("title", "")):
            url = (hit.get("album") or {}).get("cover_xl") or (hit.get("album") or {}).get("cover_big")
            if url:
                return _get(url, 20)
    return None


def from_itunes(artist, title):
    _throttle()
    d = json.loads(_get("https://itunes.apple.com/search?" + urllib.parse.urlencode(
        {"term": f"{artist} {title}".strip(), "entity": "song", "limit": 5, "country": "GB"})))
    for hit in d.get("results") or []:
        if _match(artist, title, hit.get("artistName", ""), hit.get("trackName", "")):
            url = (hit.get("artworkUrl100") or "").replace("100x100bb", "600x600bb")
            if url:
                return _get(url, 20)
    return None


def from_file(path, video=False):
    """The cover embedded in the file (or a frame 30 s into a music video)."""
    if not path or not os.path.isfile(path):
        return None
    if video:
        cmd = ["ffmpeg", "-v", "error", "-ss", "30", "-i", path, "-frames:v", "1", "-f", "image2pipe", "-vcodec", "mjpeg", "-"]
    else:
        cmd = ["ffmpeg", "-v", "error", "-i", path, "-an", "-map", "0:v:0", "-frames:v", "1", "-f", "image2pipe",
               "-vcodec", "mjpeg", "-"]
    try:
        out = subprocess.run(cmd, capture_output=True, timeout=60).stdout
    except (subprocess.TimeoutExpired, OSError):
        return None
    return out if len(out) > 1000 else None


def save(k, data, video=False):
    from PIL import Image
    im = Image.open(io.BytesIO(data)).convert("RGB")
    d, big, thumb = paths(k)
    os.makedirs(d, exist_ok=True)
    if video:          # 16:9 frame → centre-crop square for covers
        w, h = im.size
        s = min(w, h)
        im = im.crop(((w - s) // 2, (h - s) // 2, (w - s) // 2 + s, (h - s) // 2 + s))
    b = im.copy()
    b.thumbnail((BIG, BIG))
    b.save(big + ".tmp", "JPEG", quality=85, optimize=True)
    os.replace(big + ".tmp", big)
    t = im.copy()
    t.thumbnail((THUMB, THUMB))
    t.save(thumb + ".tmp", "JPEG", quality=80, optimize=True)
    os.replace(thumb + ".tmp", thumb)


def fetch_one(artist, title, path, video):
    """Find and store art for one song. Returns the source used or "" (nothing found)."""
    a, t = clean_artist(artist), clean_title(title)
    if not a and " - " in t:
        a, t = [x.strip() for x in t.split(" - ", 1)]
    k = key(artist, title)
    for name, fn in (("deezer", lambda: from_deezer(a, t)), ("itunes", lambda: from_itunes(a, t)),
                     ("file", lambda: from_file(path, False)), ("frame", lambda: from_file(path, True) if video else None)):
        try:
            data = fn()
        except Exception as e:  # noqa: BLE001 — network hiccup, bad JSON, rate limit: try the next source
            log.debug("art %s %s/%s: %s", name, a, t, e)
            data = None
        if data:
            try:
                save(k, data, video=(name == "frame"))
                return name
            except Exception as e:  # noqa: BLE001 — not an image
                log.debug("art save %s: %s", name, e)
    return ""


def todo(db):
    """Distinct songs still without art (never tried, or a miss older than RETRY_DAYS)."""
    tried = {k: (src, ts) for k, src, ts in db.execute("SELECT k, source, tried_at FROM art")}
    cutoff = time.time() - RETRY_DAYS * 86400
    seen = set()
    with sqlite3.connect(f"file:{core.LIBRARY_DB}?mode=ro", uri=True) as c:
        rows = c.execute("SELECT artist, title, path, kind, filename FROM tracks WHERE filename NOT LIKE '._%' "
                         "ORDER BY mtime DESC")
        for artist, title, path, kind, fn in rows:
            title = title or fn
            k = key(artist, title)
            if k in seen:
                continue
            seen.add(k)
            prev = tried.get(k)
            if prev and (prev[0] or prev[1] > cutoff):
                continue
            yield k, artist or "", title or "", path, kind == "video"


def run(limit=None, hours=None, workers=6, progress=None):
    """Fetch art for songs that need it. Stops after `limit` songs or `hours`. Returns counts."""
    db = art_db()
    stop_at = time.time() + hours * 3600 if hours else None
    stats = {"done": 0, "found": 0, "deezer": 0, "itunes": 0, "file": 0, "frame": 0}
    lock = threading.Lock()

    def work(item):
        k, artist, title, path, video = item
        src = fetch_one(artist, title, path, video)
        with lock:
            db.execute("INSERT OR REPLACE INTO art VALUES(?,?,?,?,?)", (k, src, time.time(), artist, title))
            stats["done"] += 1
            if src:
                stats["found"] += 1
                stats[src] += 1
            if stats["done"] % 200 == 0:
                db.commit()
                if progress:
                    progress(stats)

    with ThreadPoolExecutor(workers) as ex:
        pending = []
        for n, item in enumerate(todo(db)):
            if limit and n >= limit:
                break
            if stop_at and time.time() > stop_at:
                break
            pending.append(ex.submit(work, item))
            if len(pending) >= workers * 4:          # keep the queue short so the time budget is honoured
                pending.pop(0).result()
        for f in pending:
            f.result()
    db.commit()
    db.close()
    return stats


def art_url(artist, title, big=False):
    """URL of a song's art if we have it, else None."""
    k = key(artist, title)
    if not has_art(k):
        return None
    return f"/vibe/art/{k}{'' if big else '_t'}.jpg"
