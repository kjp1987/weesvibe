"""WEESvibe core: library search, playlist building, and the player's config feed."""
import hashlib
import json
import os
import re
import sqlite3
from datetime import datetime
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db.models import Q

from .models import Campaign, Interrupt, Layout, MediaItem, Message, Playlist, PlaylistTrack, Schedule, Track

LIBRARY_DB = getattr(settings, "VIBE_LIBRARY_DB", "/opt/wees-support/weesdj/data/library.db")
AUDIO_EXTS = (".mp3", ".m4a", ".aac", ".flac", ".wav", ".ogg")
VIDEO_EXTS = (".mp4", ".m4v", ".webm")        # what the player's browser plays reliably
DIRTY_RE = re.compile(r"\b(dirty|explicit|uncensored|xxx)\b", re.I)
CLEAN_RE = re.compile(r"\b(clean|radio edit|radio mix|censored)\b", re.I)
SKIP_RE = re.compile(r"karaoke|instrumental|acapella|a cappella|\bintro\b.*\bdj\b|\bdj tool\b|\bsfx\b", re.I)
MIN_SECONDS, MAX_SECONDS = 90, 600   # no jingles/stingers, no hour-long DJ mixes


def is_dirty(text):
    return bool(DIRTY_RE.search(text or ""))


def _norm(s):
    s = re.sub(r"\(.*?\)|\[.*?\]", "", (s or "").lower())
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def library_genres(kind="audio"):
    """Distinct genres in the WEES library with counts (for the playlist builder)."""
    if not os.path.exists(LIBRARY_DB):
        return []
    with sqlite3.connect(f"file:{LIBRARY_DB}?mode=ro", uri=True) as c:
        rows = c.execute("SELECT genre, COUNT(*) n FROM tracks WHERE kind=? AND genre<>'' "
                         "GROUP BY genre HAVING n >= 20 ORDER BY n DESC LIMIT 80", ("video" if kind == "video" else "audio",)).fetchall()
    junk = {"karaoke", "genre", "misc", "transition", "beatport", "unknown", "other"}
    return [{"genre": g, "n": n} for g, n in rows if g.strip().lower() not in junk]


SORTS = {"artist": "artist COLLATE NOCASE, title COLLATE NOCASE", "title": "title COLLATE NOCASE, artist COLLATE NOCASE",
         "newest": "mtime DESC", "year": "year DESC, artist COLLATE NOCASE", "oldest": "year ASC, artist COLLATE NOCASE",
         "bpm": "bpm ASC", "longest": "duration DESC"}


def library_page(kind="audio", genres=(), year_from=None, year_to=None, bpm_min=None, bpm_max=None, text="",
                 clean_only=True, letter="", sort="artist", page=1, per_page=50):
    """One page of the WHOLE library (every file, not de-duplicated) for browsing: (rows, total).
    Search matches every word against artist / title / filename. Uses the fast browse index when it can."""
    if not os.path.exists(LIBRARY_DB):
        raise FileNotFoundError(f"WEES library not found at {LIBRARY_DB}")
    try:
        from . import browse_index
        return browse_index.page(kind=kind, genres=genres, year_from=year_from, year_to=year_to, bpm_min=bpm_min,
                                 bpm_max=bpm_max, text=text, clean_only=clean_only, letter=letter, sort=sort,
                                 page=page, per_page=per_page)
    except (sqlite3.Error, OSError):
        pass                                   # index can't be built here (read-only dir…): slow path below
    kind = "video" if kind == "video" else "audio"
    exts = VIDEO_EXTS if kind == "video" else AUDIO_EXTS
    where = ["kind=?", "filename NOT LIKE '.\\_%' ESCAPE '\\'", f"lower(ext) IN ({','.join('?' * len(exts))})"]
    args = [kind, *exts]
    if genres:
        where.append("(" + " OR ".join("genre LIKE ?" for _ in genres) + ")"); args += [f"%{g}%" for g in genres]
    for col, op, v in (("year", ">=", year_from), ("year", "<=", year_to), ("bpm", ">=", bpm_min), ("bpm", "<=", bpm_max)):
        if v:
            where.append(f"{col} {op} ?"); args.append(float(v))
    for w in (text or "").split()[:6]:
        where.append("(artist LIKE ? OR title LIKE ? OR filename LIKE ?)"); args += [f"%{w}%"] * 3
    if letter == "#":
        where.append("NOT (upper(substr(trim(artist),1,1)) BETWEEN 'A' AND 'Z')")
    elif letter and len(letter) == 1 and letter.isalpha():
        where.append("upper(substr(trim(artist),1,1)) = ?"); args.append(letter.upper())
    if clean_only:
        for w in ("dirty", "explicit", "uncensored"):
            where.append("lower(filename) NOT LIKE ?"); args.append(f"%{w}%")
    for w in ("karaoke", "acapella", "a cappella", "instrumental", "dj tool", "transition"):   # not for venues
        where.append("lower(filename) NOT LIKE ?"); args.append(f"%{w}%")
    where.append("duration BETWEEN ? AND ?"); args += [MIN_SECONDS, MAX_SECONDS]
    sql_where = " WHERE " + " AND ".join(where)
    per_page = max(10, min(200, int(per_page or 50)))
    page = max(1, int(page or 1))
    with sqlite3.connect(f"file:{LIBRARY_DB}?mode=ro", uri=True) as c:
        total = c.execute("SELECT COUNT(*) FROM tracks" + sql_where, args).fetchone()[0]
        rows = c.execute("SELECT rowid, path, artist, title, genre, year, bpm, duration, filename FROM tracks" + sql_where +
                         f" ORDER BY {SORTS.get(sort, SORTS['artist'])} LIMIT ? OFFSET ?",
                         [*args, per_page, (page - 1) * per_page]).fetchall()
    out = []
    for rid, path, artist, title, genre, year, bpm, dur, fn in rows:
        label = f"{artist} {title} {fn}"
        out.append({"id": rid, "path": path, "artist": artist or "", "title": title or fn, "genre": genre or "",
                    "year": year or None, "bpm": bpm or None, "duration": dur or 0, "clean": not is_dirty(label),
                    "video": kind == "video"})
    return out, total


def library_search(genres=(), year_from=None, year_to=None, bpm_min=None, bpm_max=None,
                   text="", clean_only=True, limit=200, seed=None, kind="audio", order="random",
                   new_since=None, exclude_paths=()):
    """Pick tracks from the WEES library. Returns dicts, de-duplicated by artist+title,
    preferring clean versions; explicit versions dropped when clean_only."""
    if not os.path.exists(LIBRARY_DB):
        raise FileNotFoundError(f"WEES library not found at {LIBRARY_DB}")
    sql = ["SELECT path, artist, title, genre, year, bpm, duration, size, ext, filename, rowid FROM tracks "
           "WHERE kind=? AND duration BETWEEN ? AND ?"]
    kind = "video" if kind == "video" else "audio"
    exts = VIDEO_EXTS if kind == "video" else AUDIO_EXTS
    args = [kind, MIN_SECONDS, MAX_SECONDS]
    if genres:
        sql.append("AND (" + " OR ".join("genre LIKE ?" for _ in genres) + ")")
        args += [f"%{g}%" for g in genres]
    if year_from:
        sql.append("AND year >= ?"); args.append(int(year_from))
    if year_to:
        sql.append("AND year <= ?"); args.append(int(year_to))
    if bpm_min:
        sql.append("AND bpm >= ?"); args.append(float(bpm_min))
    if bpm_max:
        sql.append("AND bpm <= ?"); args.append(float(bpm_max))
    if text:
        sql.append("AND (artist LIKE ? OR title LIKE ? OR path LIKE ?)"); args += [f"%{text}%"] * 3
    if new_since:
        sql.append("AND mtime >= ?"); args.append(float(new_since))
    sql.append("ORDER BY RANDOM() LIMIT ?" if order == "random" else "ORDER BY artist, title LIMIT ?")
    args.append(int(limit) * 4)
    with sqlite3.connect(f"file:{LIBRARY_DB}?mode=ro", uri=True) as c:
        rows = c.execute(" ".join(sql), args).fetchall()
    best = {}
    exclude_paths = set(exclude_paths or ())
    for path, artist, title, genre, year, bpm, dur, size, ext, fn, rid in rows:
        if path in exclude_paths:
            continue
        if (ext or "").lower() not in exts or (fn or "").startswith("._"):    # macOS resource-fork junk
            continue
        label = f"{artist} {title} {fn}"
        if SKIP_RE.search(label):
            continue
        dirty = is_dirty(label)
        if clean_only and dirty:
            continue
        key = (_norm(artist), _norm(title)) if title else (path,)
        rank = 2 if CLEAN_RE.search(label) else (0 if dirty else 1)
        cur = best.get(key)
        if cur is None or rank > cur["_rank"]:
            best[key] = {"id": rid, "path": path, "artist": artist or "", "title": title or fn, "genre": genre or "",
                         "clean": not dirty, "video": kind == "video",
                         "year": year or None, "bpm": bpm or None, "duration": dur or 0, "size": size or 0,
                         "ext": (ext or ".mp3").lower(), "_rank": rank}
    out = list(best.values())[: int(limit)]
    for r in out:
        r.pop("_rank", None)
    return out


def track_for(row):
    t, _ = Track.objects.update_or_create(path=row["path"], defaults={
        k: row[k] for k in ("artist", "title", "genre", "year", "bpm", "duration", "size", "ext")})
    return t


def fill_playlist(playlist, rows, replace=True):
    """Put library rows into a playlist (in order)."""
    if replace:
        playlist.items.all().delete()
    start = 0 if replace else (playlist.items.count())
    for i, row in enumerate(rows):
        PlaylistTrack.objects.get_or_create(playlist=playlist, track=track_for(row),
                                            defaults={"position": start + i})
    playlist.save(update_fields=["updated_at"])
    return playlist.items.count()


# --- what's on now -----------------------------------------------------------------

def local_now(site, now=None):
    tz = ZoneInfo(site.timezone or "Europe/London")
    return (now.astimezone(tz) if now else datetime.now(tz))


def current_block(site, now=None):
    """The schedule block in force at the site right now (highest priority, then latest start)."""
    ln = local_now(site, now)
    live = [s for s in site.schedules.all() if s.covers(ln)]
    live.sort(key=lambda s: (s.priority, s.start), reverse=True)
    return live[0] if live else None


# --- the player feed --------------------------------------------------------------

def _messages_for(site):
    return Message.objects.filter(group=site.group, active=True).filter(
        Q(sites=site) | Q(sites__isnull=True)).distinct()


def player_config(player, base_url=""):
    """Everything a player needs to run offline: schedule, playlists, tracks, messages, screens.
    `version` changes whenever anything in it changes, so the player only re-syncs on change."""
    site = player.site
    blocks = list(site.schedules.filter(active=True).select_related("playlist", "stream"))
    pl_ids = {b.playlist_id for b in blocks if b.playlist_id} | {b.video_playlist_id for b in blocks if b.video_playlist_id}
    if site.default_playlist_id:
        pl_ids.add(site.default_playlist_id)
    from .models import Blocked, NewMusic
    blk = list(Blocked.objects.filter(group=site.group))
    blocked = {b.track_id for b in blk if b.track_id}
    blocked_artists = [b.artist.lower() for b in blk if b.artist]
    fresh = {}                                     # playlist id -> this venue's new-music picks
    for nm in NewMusic.objects.filter(site=site, playlist_id__in=pl_ids).prefetch_related("tracks"):
        fresh[nm.playlist_id] = list(nm.tracks.all())
    playlists, tracks = {}, {}
    for pl in Playlist.objects.filter(pk__in=pl_ids).prefetch_related("items__track"):
        ids = []
        for t in [it.track for it in pl.items.all()] + fresh.get(pl.pk, []):
            if site.clean_only and is_dirty(f"{t.artist} {t.title} {t.path}"):
                continue
            if t.pk in blocked or t.pk in ids:
                continue
            if blocked_artists and any(a in (t.artist or "").lower() for a in blocked_artists):
                continue
            ids.append(t.pk)
            tracks[str(t.pk)] = {"url": f"{base_url}/api/vibe/media/track/{t.pk}", "size": t.size, "ext": t.ext,
                                 "artist": t.artist, "title": t.title, "duration": t.duration,
                                 "video": t.is_video}
        playlists[str(pl.pk)] = {"name": pl.name, "shuffle": pl.shuffle, "tracks": ids, "kind": pl.kind}

    screens = screens_config(site, base_url)

    messages = [{"id": m.pk, "name": m.name, "url": f"{base_url}/api/vibe/media/message/{m.pk}",
                 "ext": "." + m.audio.name.rsplit(".", 1)[-1].lower(), "size": _size(m.audio),
                 "every_songs": m.every_songs, "days": m.days or [],
                 "start": m.start.strftime("%H:%M") if m.start else None,
                 "end": m.end.strftime("%H:%M") if m.end else None,
                 "starts_on": m.starts_on.isoformat() if m.starts_on else None,
                 "ends_on": m.ends_on.isoformat() if m.ends_on else None} for m in _messages_for(site)]

    cfg = {
        "player": {"id": player.pk, "name": player.name, "zone": player.zone},
        "site": {"id": site.pk, "name": site.name, "timezone": site.timezone,
                 "default_volume": site.default_volume, "default_playlist": site.default_playlist_id,
                 "clean_only": site.clean_only,
                 "download_start": site.download_start.strftime("%H:%M") if hasattr(site.download_start, "strftime") else str(site.download_start)[:5],
                 "download_end": site.download_end.strftime("%H:%M") if hasattr(site.download_end, "strftime") else str(site.download_end)[:5]},
        "schedule": [{"id": b.pk, "name": str(b), "days": [int(d) for d in b.days or []],
                      "start": b.start.strftime("%H:%M"), "end": b.end.strftime("%H:%M"),
                      "playlist": b.playlist_id, "volume": b.volume, "priority": b.priority,
                      "video_playlist": b.video_playlist_id if b.video_share else None,
                      "video_share": min(100, b.video_share or 0),
                      "stream": b.stream.url if b.stream_id else None,
                      "layout": b.layout_id, "campaign": b.campaign_id}
                     for b in blocks],
        "playlists": playlists, "tracks": tracks, "messages": messages, **screens,
    }
    cfg["version"] = hashlib.sha1(json.dumps(cfg, sort_keys=True, default=str).encode()).hexdigest()[:16]
    return cfg


def config_version(player, base_url=""):
    """The player's config version, cached briefly so 15-second heartbeats stay cheap."""
    from django.core.cache import cache
    key = f"vibe:cfgver:{player.pk}"
    v = cache.get(key)
    if v is None:
        v = player_config(player, base_url)["version"]
        cache.set(key, v, 30)
    return v


def _size(f):
    try:
        return f.size
    except (OSError, ValueError):
        return 0


def player_may_fetch(player, kind, obj):
    """A player may only download media that is in its own config (never browse the library)."""
    site = player.site
    if kind == "track":
        from .models import NewMusic
        if (Playlist.objects.filter(Q(schedules__site=site) | Q(default_for=site) | Q(mixed_into__site=site),
                                    items__track=obj).exists()
                or NewMusic.objects.filter(site=site, tracks=obj).exists()):
            return True
        from .models import GameRun          # a music-round clip in tonight's quiz
        return any(obj.pk in (r.state.get("clips") or []) for r in GameRun.objects.filter(site=site, active=True))
    if kind == "message":
        return obj.group_id == site.group_id and obj.active
    if kind == "media":
        return obj.group_id == site.group_id
    return False


# --- screens (Xibo-style layouts) -------------------------------------------------------

def _media_entry(m, base_url):
    return {"url": f"{base_url}/api/vibe/media/media/{m.pk}", "ext": "." + m.file.name.rsplit(".", 1)[-1].lower(),
            "size": m.size or _size(m.file), "kind": m.kind, "name": m.name}


def layout_json(lay, base_url="", media=None, url_for=None):
    """A layout as the renderer reads it. `media` collects the media it uses (id -> entry)."""
    media = {} if media is None else media
    url_for = url_for or (lambda m: _media_entry(m, base_url))
    if lay.background_media_id:
        media[str(lay.background_media_id)] = url_for(lay.background_media)
    regions = []
    for r in lay.regions.all():
        widgets = []
        for w in r.widgets.all():
            if not w.active:
                continue
            if w.media_id:
                media[str(w.media_id)] = url_for(w.media)
            widgets.append({"id": w.pk, "kind": w.kind, "duration": w.duration, "media": w.media_id,
                            "stream": w.stream.url if w.stream_id else (w.options or {}).get("url"),
                            "options": w.options or {}})
        regions.append({"id": r.pk, "name": r.name, "left": r.left, "top": r.top, "width": r.width,
                        "height": r.height, "z": r.z, "widgets": widgets})
    return {"id": lay.pk, "name": lay.name, "width": lay.width, "height": lay.height,
            "background": lay.background, "background_media": lay.background_media_id, "regions": regions}


def screens_config(site, base_url=""):
    """Every layout/campaign/interrupt the venue's customer has, plus the media they use, so the
    box can switch screens (schedule, takeover, interrupt) instantly and offline."""
    media = {}
    layouts = {str(l.pk): layout_json(l, base_url, media) for l in Layout.objects.filter(group=site.group)
               .select_related("background_media").prefetch_related("regions__widgets__media", "regions__widgets__stream")}
    campaigns = {str(c.pk): [{"layout": i.layout_id, "seconds": i.seconds} for i in c.items.all()]
                 for c in Campaign.objects.filter(group=site.group).prefetch_related("items")}
    interrupts = [{"id": i.pk, "name": i.name, "layout": i.layout_id, "every_minutes": i.every_minutes,
                   "seconds": i.seconds, "days": i.days or [],
                   "start": i.start.strftime("%H:%M") if i.start else None,
                   "end": i.end.strftime("%H:%M") if i.end else None,
                   "starts_on": i.starts_on.isoformat() if i.starts_on else None,
                   "ends_on": i.ends_on.isoformat() if i.ends_on else None}
                  for i in Interrupt.objects.filter(group=site.group, active=True)
                  .filter(Q(sites=site) | Q(sites__isnull=True)).distinct()]
    return {"layouts": layouts, "campaigns": campaigns, "interrupts": interrupts, "media": media}


# --- live widget data (weather / RSS), fetched by WSS and cached ------------------------------

def _http_get(url, timeout=8):
    import urllib.request
    req = urllib.request.Request(url, headers={"User-Agent": "WEESvibe/1.0 (+https://wees.uk)"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


WEATHER_CODES = {0: "Clear", 1: "Mainly clear", 2: "Partly cloudy", 3: "Overcast", 45: "Fog", 48: "Fog",
                 51: "Drizzle", 53: "Drizzle", 55: "Drizzle", 61: "Light rain", 63: "Rain", 65: "Heavy rain",
                 71: "Light snow", 73: "Snow", 75: "Heavy snow", 80: "Showers", 81: "Showers", 82: "Heavy showers",
                 95: "Thunderstorm", 96: "Thunderstorm", 99: "Thunderstorm"}


def geocode(place):
    """Town/postcode -> (lat, lon, label) via Open-Meteo's free geocoder (no key)."""
    from urllib.parse import quote
    data = json.loads(_http_get(f"https://geocoding-api.open-meteo.com/v1/search?count=1&language=en&name={quote(place)}"))
    r = (data.get("results") or [None])[0]
    if not r:
        return None
    return r["latitude"], r["longitude"], ", ".join(x for x in (r.get("name"), r.get("admin1")) if x)


def weather(lat, lon):
    from django.core.cache import cache
    key = f"vibe:wx:{round(float(lat), 2)}:{round(float(lon), 2)}"
    hit = cache.get(key)
    if hit:
        return hit
    d = json.loads(_http_get(
        f"https://api.open-meteo.com/v1/forecast?latitude={lat}&longitude={lon}"
        "&current=temperature_2m,weather_code,wind_speed_10m&daily=temperature_2m_max,temperature_2m_min,weather_code"
        "&timezone=Europe%2FLondon&forecast_days=3"))
    cur, daily = d.get("current", {}), d.get("daily", {})
    out = {"temp": round(cur.get("temperature_2m", 0)), "summary": WEATHER_CODES.get(cur.get("weather_code"), ""),
           "wind": round(cur.get("wind_speed_10m", 0)),
           "days": [{"date": daily["time"][i], "max": round(daily["temperature_2m_max"][i]),
                     "min": round(daily["temperature_2m_min"][i]),
                     "summary": WEATHER_CODES.get(daily["weather_code"][i], "")}
                    for i in range(len(daily.get("time", [])))]}
    cache.set(key, out, 900)
    return out


def rss_items(url, limit=15):
    import xml.etree.ElementTree as ET
    from django.core.cache import cache
    key = "vibe:rss:" + hashlib.sha1(url.encode()).hexdigest()
    hit = cache.get(key)
    if hit is not None:
        return hit
    root = ET.fromstring(_http_get(url))
    items = []
    for it in root.iter():
        tag = it.tag.rsplit("}", 1)[-1]
        if tag in ("item", "entry"):
            title = next((c.text for c in it if c.tag.rsplit("}", 1)[-1] == "title"), "") or ""
            if title.strip():
                items.append(title.strip())
        if len(items) >= limit:
            break
    cache.set(key, items, 600)
    return items


def widget_data(site):
    """Live data for the venue's weather + RSS widgets: {widget_id: data}. Errors leave the widget's last data."""
    from .models import Widget
    out = {}
    for w in Widget.objects.filter(region__layout__group=site.group, kind__in=("weather", "rss"), active=True):
        o = w.options or {}
        try:
            if w.kind == "weather" and o.get("lat") and o.get("lon"):
                out[str(w.pk)] = weather(o["lat"], o["lon"])
            elif w.kind == "rss" and o.get("url"):
                out[str(w.pk)] = {"items": rss_items(o["url"])}
        except Exception:  # noqa: BLE001 — a dead feed mustn't break the screens
            continue
    return out


# --- listen in (player audio -> Icecast) -----------------------------------------------------

def listen_mount(player):
    """An unguessable Icecast mount for this player's listen-in stream."""
    return "/vibe-" + hashlib.sha1(f"listen:{player.token}".encode()).hexdigest()[:20] + ".mp3"


def listen_info(player):
    """Where the player should send its audio (if someone is listening) and where WSS plays it from."""
    src = getattr(settings, "VIBE_ICECAST_SOURCE", "")       # icecast://source:password@host:port
    pub = getattr(settings, "VIBE_ICECAST_PUBLIC", "")       # https://host:port
    if not (src and pub):
        return None
    mount = listen_mount(player)
    return {"push": src.rstrip("/") + mount, "url": pub.rstrip("/") + mount}


def library_rows(ids):
    """Library rows by their ids (sqlite rowid), for 'add these to a playlist' and previews."""
    ids = [int(i) for i in ids][:1000]
    if not ids or not os.path.exists(LIBRARY_DB):
        return []
    q = ",".join("?" * len(ids))
    with sqlite3.connect(f"file:{LIBRARY_DB}?mode=ro", uri=True) as c:
        rows = c.execute(f"SELECT rowid, path, artist, title, genre, year, bpm, duration, size, ext, filename, kind "
                         f"FROM tracks WHERE rowid IN ({q})", ids).fetchall()
    by = {r[0]: r for r in rows}
    out = []
    for i in ids:
        r = by.get(i)
        if r:
            out.append({"id": r[0], "path": r[1], "artist": r[2] or "", "title": r[3] or r[10], "genre": r[4] or "",
                        "year": r[5] or None, "bpm": r[6] or None, "duration": r[7] or 0, "size": r[8] or 0,
                        "ext": (r[9] or "").lower(), "video": r[11] == "video"})
    return out


def library_stats():
    if not os.path.exists(LIBRARY_DB):
        return {}
    with sqlite3.connect(f"file:{LIBRARY_DB}?mode=ro", uri=True) as c:
        return dict(c.execute("SELECT kind, COUNT(*) FROM tracks GROUP BY kind").fetchall())
