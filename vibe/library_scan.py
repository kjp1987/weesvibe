"""Nightly incremental rescan of the WEES music library (the NAS Music-Videos share) into the WEES DJ
library DB that WEESvibe (and WEES DJ) search.

Over the WAN a full re-stat of ~300k files takes hours, so instead: list every folder's file NAMES
(parallel, one readdir per folder), add only files the DB doesn't know (tags via ffprobe, the same rules
as the WEES DJ scanner) and drop rows whose files have gone. Safety: if the share isn't mounted or looks
empty/broken, or too much would be deleted, nothing is removed.
"""
import json
import os
import re
import sqlite3
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor

AUDIO = {".mp3", ".wav", ".flac", ".m4a", ".aiff", ".aif", ".ogg", ".aac", ".wma", ".alac"}
VIDEO = {".mp4", ".m4v", ".mov", ".avi", ".mkv", ".wmv", ".webm"}
EXTS = AUDIO | VIDEO
MAX_DELETE_SHARE = 0.05        # never delete more than 5% of the library in one night

CAMELOT = {
    "abm": "1A", "g#m": "1A", "b": "1B", "ebm": "2A", "d#m": "2A", "f#": "2B", "gb": "2B",
    "bbm": "3A", "a#m": "3A", "db": "3B", "c#": "3B", "fm": "4A", "ab": "4B", "g#": "4B",
    "cm": "5A", "eb": "5B", "d#": "5B", "gm": "6A", "bb": "6B", "a#": "6B", "dm": "7A", "f": "7B",
    "am": "8A", "c": "8B", "em": "9A", "g": "9B", "bm": "10A", "d": "10B", "f#m": "11A", "gbm": "11A",
    "a": "11B", "c#m": "12A", "dbm": "12A", "e": "12B",
}
GENRE_MAP = [
    (r"drum|d&b|dnb|liquid|jungle", "DnB"), (r"\bhouse|tech ?house|deep|bass ?house", "House"),
    (r"techno", "Techno"), (r"trance", "Trance"), (r"dancehall|reggae|bashment", "Dancehall"),
    (r"hip ?hop|rap|trap|grime|drill", "Hip-Hop"), (r"r&b|rnb|soul", "RnB"),
    (r"disco|funk|nu ?disco", "Disco"), (r"pop", "Pop"), (r"dance|edm|electro|club", "Dance"),
    (r"garage|ukg|2 ?step|bassline", "Garage"), (r"hardstyle|hardcore|happy ?hard", "Hard Dance"),
    (r"rock|indie|metal", "Rock"), (r"afro", "Afrobeats"), (r"latin|reggaeton", "Latin"),
    (r"commercial|chart|mash", "Chart"),
]
YEAR_RE = re.compile(r"(19[6-9]\d|20[0-3]\d)")


def camelot(k):
    if not k or k == "-":
        return ""
    k = str(k).strip()
    if re.fullmatch(r"(?i)\d{1,2}[ab]", k):
        return k.upper()
    return CAMELOT.get(k.lower().replace("min", "m").replace("maj", "").replace(" ", ""), "")


def norm_genre(g):
    g = (g or "").strip()
    for pat, name in GENRE_MAP:
        if re.search(pat, g, re.I):
            return name
    return g.title() if g and g != "-" else ""


def parse_name(fn):
    base = re.sub(r"\.[^.]+$", "", fn)
    base = re.sub(r"^\s*\d{1,3}[\s._-]+", "", base).replace("_", " ").replace("--", " - ").strip()
    m = re.match(r"(.+?)\s*[-–]\s*(.+)", base)
    return (m.group(1).strip()[:200], m.group(2).strip()[:200]) if m else ("", base[:200])


def pick_year(tags, top, path):
    for k in ("date", "year", "originalyear", "originaldate"):
        m = YEAR_RE.search(str(tags.get(k, "")))
        if m:
            return int(m.group(1))
    m = YEAR_RE.search(top) or YEAR_RE.search(path)
    if m:
        return int(m.group(1))
    d = re.search(r"\b([7-9]0)s\b", top, re.I)
    return 1900 + int(d.group(1)) if d else None


def probe(path):
    try:
        out = subprocess.run(["ffprobe", "-v", "quiet", "-print_format", "json", "-show_format", path],
                             capture_output=True, text=True, timeout=60).stdout
        fmt = json.loads(out).get("format", {})
    except Exception:  # noqa: BLE001
        return {}, 0.0, 0
    tags = {k.lower(): v for k, v in (fmt.get("tags") or {}).items()}
    return tags, float(fmt.get("duration") or 0), int(fmt.get("bit_rate") or 0)


def row_for(path, root):
    fn = os.path.basename(path)
    ext = os.path.splitext(fn)[1].lower()
    top = os.path.relpath(path, root).split(os.sep)[0]
    st = os.stat(path)
    tags, dur, br = probe(path)
    g = lambda *ks: next((tags[k] for k in ks if k in tags and str(tags[k]).strip()), "")  # noqa: E731
    artist, title = g("artist", "author", "album_artist"), g("title")
    if not artist or not title:
        pa, pt = parse_name(fn)
        artist, title = artist or pa, title or pt
    bpm = g("bpm", "tbpm")
    try:
        bpm = float(re.sub(r"[^\d.]", "", str(bpm))) if bpm else None
    except ValueError:
        bpm = None
    key = g("initial_key", "initialkey", "tkey", "key")
    return (path, fn, ext, "video" if ext in VIDEO else "audio", st.st_size, st.st_mtime, artist[:200], title[:200],
            pick_year(tags, top, path), norm_genre(g("genre")), bpm, key, camelot(key), round(dur, 1), br, top,
            time.time())


def list_dir(path):
    """(subdirs, media file paths) of one folder — names only, no per-file stat."""
    subdirs, files = [], []
    try:
        with os.scandir(path) as it:
            for e in it:
                if e.name.startswith(".") or e.name.startswith("@"):
                    continue          # Synology @eaDir etc.
                try:
                    if e.is_dir(follow_symlinks=False):
                        subdirs.append(e.path)
                    elif os.path.splitext(e.name)[1].lower() in EXTS:
                        files.append(e.path)
                except OSError:
                    continue
    except OSError:
        return None
    return subdirs, files


def rescan(root, db, log=print, workers=12, dry_run=False):
    """Bring the library DB in line with the share. Returns a summary dict."""
    t0 = time.time()
    if not os.path.ismount(root) and not os.path.isdir(root):
        raise RuntimeError(f"{root} isn't available — is the NAS share mounted?")
    first = list_dir(root)
    if not first or not first[0]:
        raise RuntimeError(f"{root} looks empty — not touching the library.")
    conn = sqlite3.connect(db, timeout=60)
    known = {r[0] for r in conn.execute("SELECT path FROM tracks")}
    on_disk, failed_dirs = set(), set()
    level = [root]
    with ThreadPoolExecutor(max_workers=workers) as ex:
        dirs_walked = 0
        while level:
            nxt = []
            for path, res in zip(level, ex.map(list_dir, level)):
                dirs_walked += 1
                if res is None:
                    failed_dirs.add(path)
                    continue
                subdirs, files = res
                nxt += subdirs
                on_disk.update(files)
            level = nxt
        new = sorted(on_disk - known)
        log(f"walked {dirs_walked} folders in {time.time() - t0:.0f}s: {len(on_disk)} media files, "
            f"{len(new)} new, {len(failed_dirs)} folders unreadable")
        rows = []
        for r in ex.map(lambda p: _safe_row(p, root), new):
            if r:
                rows.append(r)
    gone = [p for p in known - on_disk
            if p.startswith(root) and not any(p.startswith(d + os.sep) for d in failed_dirs)]
    delete_ok = len(gone) <= MAX_DELETE_SHARE * max(1, len(known))
    if not delete_ok:
        log(f"NOT deleting {len(gone)} missing files (over {int(MAX_DELETE_SHARE * 100)}% of the library — "
            "looks like a NAS problem, check the share)")
    if not dry_run:
        if rows:
            conn.executemany("INSERT OR REPLACE INTO tracks VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
        if gone and delete_ok:
            conn.executemany("DELETE FROM tracks WHERE path = ?", [(p,) for p in gone])
        conn.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT)")
        conn.execute("INSERT OR REPLACE INTO meta VALUES ('last_rescan', ?)", (str(time.time()),))
        conn.commit()
    total = conn.execute("SELECT COUNT(*) FROM tracks").fetchone()[0]
    conn.close()
    out = {"added": len(rows), "removed": len(gone) if delete_ok else 0, "skipped_delete": 0 if delete_ok else len(gone),
           "total": total, "seconds": round(time.time() - t0), "unreadable_folders": len(failed_dirs)}
    log(f"rescan done: {out}")
    return out


def _safe_row(path, root):
    try:
        return row_for(path, root)
    except OSError:
        return None
