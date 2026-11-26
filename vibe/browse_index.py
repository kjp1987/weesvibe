"""A fast browse index over the WEES library for the "Browse music" pages.

library.db (owned by WEES DJ) is one big unindexed table; paging 200k songs A–Z with filters there takes
seconds. This builds browse.db beside it: only playable rows (no macOS junk, karaoke, DJ tools, jingles or
hour-long mixes), a cleaned artist for sorting / A–Z, indexes for every sort, and an FTS5 table so
searching every word is instant. Rebuilt after the nightly rescan, or whenever library.db is newer."""
import html
import os
import re
import sqlite3
import threading
import time

from . import core

_lock = threading.Lock()
_JUNK_LEAD = re.compile(r"^\s*(\d{1,3}[\s._-]+)+")
SKIP = ("karaoke", "acapella", "a cappella", "instrumental", "dj tool", "transition")


def path():
    return os.path.join(os.path.dirname(core.LIBRARY_DB), "vibe_browse.db")


def fresh():
    p = path()
    return os.path.exists(p) and os.path.exists(core.LIBRARY_DB) and os.path.getmtime(p) >= os.path.getmtime(core.LIBRARY_DB)


def build():
    """(Re)build browse.db from library.db. ~10–20 s for 300k rows."""
    with _lock:
        src = sqlite3.connect(f"file:{core.LIBRARY_DB}?mode=ro", uri=True)
        tmp = path() + ".tmp"
        if os.path.exists(tmp):
            os.unlink(tmp)
        dst = sqlite3.connect(tmp)
        dst.executescript("""
            PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF;
            CREATE TABLE b(id INTEGER PRIMARY KEY, kind TEXT, artist TEXT, title TEXT, sort_artist TEXT, sort_title TEXT,
                           letter TEXT, genre TEXT, year INTEGER, bpm REAL, duration REAL, mtime REAL, dirty INTEGER, filename TEXT);
            CREATE VIRTUAL TABLE f USING fts5(artist, title, filename, content='b', content_rowid='id',
                                              tokenize='unicode61 remove_diacritics 2');
        """)
        rows = []
        q = ("SELECT rowid, kind, artist, title, genre, year, bpm, duration, mtime, filename, ext FROM tracks "
             "WHERE duration BETWEEN ? AND ?")
        for rid, kind, artist, title, genre, year, bpm, dur, mtime, fn, ext in src.execute(q, (core.MIN_SECONDS, core.MAX_SECONDS)):
            fn = fn or ""
            if fn.startswith("._"):
                continue
            exts = core.VIDEO_EXTS if kind == "video" else core.AUDIO_EXTS
            if (ext or "").lower() not in exts:
                continue
            low = fn.lower()
            if any(w in low for w in SKIP):
                continue
            a = " ".join(html.unescape(_JUNK_LEAD.sub("", artist or "")).split())
            t = " ".join(html.unescape(title or os.path.splitext(fn)[0]).split())
            if not a and " - " in t:                       # untagged file: "Artist - Title"
                a, t = [x.strip() for x in t.split(" - ", 1)]
            sa = a.lower()[4:] if a.lower().startswith("the ") else a.lower()
            sa = sa or "~"                                 # no artist: sort last
            first = (sa[:1] or "#").upper()
            letter = first if "A" <= first <= "Z" else "#"
            rows.append((rid, kind, a, t, sa, t.lower(), letter, genre or "", year or None, bpm or None, dur or 0,
                         mtime or 0, 1 if core.is_dirty(f"{artist} {title} {fn}") else 0, fn))
        dst.executemany("INSERT INTO b VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
        dst.execute("INSERT INTO f(rowid, artist, title, filename) SELECT id, artist, title, filename FROM b")
        dst.executescript("""
            CREATE INDEX b_artist ON b(kind, dirty, sort_artist, sort_title);
            CREATE INDEX b_title ON b(kind, dirty, sort_title);
            CREATE INDEX b_new ON b(kind, dirty, mtime);
            CREATE INDEX b_year ON b(kind, dirty, year);
            CREATE INDEX b_letter ON b(kind, dirty, letter, sort_artist);
            CREATE INDEX b_genre ON b(genre);
            ANALYZE;
        """)
        dst.commit()
        dst.close()
        src.close()
        os.replace(tmp, path())
        return len(rows)


def ensure():
    if not fresh():
        build()


SORTS = {"artist": "sort_artist, sort_title", "title": "sort_title, sort_artist", "newest": "mtime DESC",
         "year": "year DESC, sort_artist", "oldest": "year ASC, sort_artist", "bpm": "bpm ASC", "longest": "duration DESC"}


def page(kind="audio", genres=(), year_from=None, year_to=None, bpm_min=None, bpm_max=None, text="",
         clean_only=True, letter="", sort="artist", page=1, per_page=50):
    ensure()
    kind = "video" if kind == "video" else "audio"
    where, args = ["b.kind = ?"], [kind]
    if clean_only:
        where.append("b.dirty = 0")
    if genres:
        where.append("(" + " OR ".join("b.genre LIKE ?" for _ in genres) + ")")
        args += [f"%{g}%" for g in genres]
    for col, op, v in (("year", ">=", year_from), ("year", "<=", year_to), ("bpm", ">=", bpm_min), ("bpm", "<=", bpm_max)):
        if v:
            where.append(f"b.{col} {op} ?")
            args.append(float(v))
    if letter:
        where.append("b.letter = ?")
        args.append("#" if letter == "#" else letter.upper()[:1])
    frm = "b"
    words = [re.sub(r'["*^():]', "", w) for w in (text or "").split()[:6]]
    words = [w for w in words if w]
    if words:
        frm = "b JOIN f ON f.rowid = b.id"
        where.append("f MATCH ?")
        args.append(" ".join(f'"{w}"*' for w in words))
    sql_where = " WHERE " + " AND ".join(where)
    per_page = max(10, min(200, int(per_page or 50)))
    page = max(1, int(page or 1))
    order = ", ".join("b." + x.strip() for x in SORTS.get(sort, SORTS["artist"]).split(","))
    if words and sort in ("", "artist", "relevance"):
        order = "bm25(f, 10.0, 6.0, 1.0), b.sort_artist"       # best match first (artist > title > file name)
    with sqlite3.connect(f"file:{path()}?mode=ro", uri=True) as c:
        total = c.execute(f"SELECT COUNT(*) FROM {frm}{sql_where}", args).fetchone()[0]
        rows = c.execute(f"SELECT b.id, b.artist, b.title, b.genre, b.year, b.bpm, b.duration, b.dirty FROM {frm}{sql_where} "
                         f"ORDER BY {order} LIMIT ? OFFSET ?", [*args, per_page, (page - 1) * per_page]).fetchall()
    return [{"id": r[0], "artist": r[1], "title": r[2], "genre": r[3], "year": r[4], "bpm": r[5], "duration": r[6],
             "clean": not r[7], "video": kind == "video"} for r in rows], total
