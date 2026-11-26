"""Keeping venue music fresh (modelled on Soundtrack/Startle/Ambie):

* Playlists with auto-refresh swap `refresh_pct`% of their tracks for new library matches of the same
  filters — daily ("stations"), weekly or monthly. Hand-added (pinned) tracks are never removed; blocked
  songs/artists never come in.
* A venue's "new music share" mixes in songs newly added to the library (last 90 days) that suit each
  playlist it uses, rebuilt every morning.
"""
import logging
import random
import time
from datetime import timedelta

from django.db.models import Q
from django.utils import timezone

from . import core
from .models import Blocked, NewMusic, Playlist, PlaylistTrack, Site

log = logging.getLogger(__name__)
DUE = {"daily": timedelta(hours=20), "weekly": timedelta(days=6, hours=20), "monthly": timedelta(days=29)}
NEW_DAYS = 90
SEARCH_KEYS = ("genres", "year_from", "year_to", "bpm_min", "bpm_max", "text", "clean_only", "kind")


def _criteria(pl):
    c = {k: v for k, v in (pl.criteria or {}).items() if k in SEARCH_KEYS}
    c["kind"] = pl.kind
    return c


def _blocked_for(group):
    if group is None:
        return set(), []
    rows = Blocked.objects.filter(group=group)
    return ({b.track.path for b in rows if b.track_id},
            [b.artist.lower() for b in rows if b.artist])


def _ok(row, blocked_paths, blocked_artists):
    a = (row.get("artist") or "").lower()
    return row["path"] not in blocked_paths and not any(x and x in a for x in blocked_artists)


def due(pl, now=None):
    now = now or timezone.now()
    return pl.refresh in DUE and (pl.last_refreshed is None or now - pl.last_refreshed >= DUE[pl.refresh])


def refresh_playlist(pl, force=False):
    """Swap a share of the playlist's (unpinned) tracks for fresh matches. Returns (removed, added)."""
    if not (force or due(pl)):
        return 0, 0
    if not (pl.criteria or {}).get("genres") and not any((pl.criteria or {}).get(k) for k in SEARCH_KEYS[1:6]):
        pl.last_refreshed = timezone.now()          # built by hand with no filters: nothing to match against
        pl.save(update_fields=["last_refreshed"])
        return 0, 0
    items = list(pl.items.select_related("track").filter(pinned=False).order_by("added_at", "pk"))
    n = max(1, round(len(items) * max(1, min(100, pl.refresh_pct)) / 100)) if items else 0
    have = set(pl.items.values_list("track__path", flat=True))
    bp, ba = _blocked_for(pl.group)
    want = n or int((pl.criteria or {}).get("limit") or 100)
    rows = [r for r in core.library_search(**_criteria(pl), limit=want * 4, exclude_paths=have)
            if _ok(r, bp, ba)][:want]
    out = items[:len(rows)] if items else []
    for it in out:
        it.delete()
    pos = (pl.items.order_by("-position").values_list("position", flat=True).first() or 0) + 1
    for i, r in enumerate(rows):
        PlaylistTrack.objects.get_or_create(playlist=pl, track=core.track_for(r), defaults={"position": pos + i})
    pl.last_refreshed = timezone.now()
    pl.save(update_fields=["last_refreshed", "updated_at"])
    return len(out), len(rows)


def site_playlists(site):
    ids = set(site.schedules.filter(active=True).exclude(playlist=None).values_list("playlist_id", flat=True))
    ids |= set(site.schedules.filter(active=True).exclude(video_playlist=None).values_list("video_playlist_id", flat=True))
    if site.default_playlist_id:
        ids.add(site.default_playlist_id)
    return Playlist.objects.filter(pk__in=ids)


def build_new_music(site):
    """Today's new-music picks for each playlist the venue uses (its new_music_share %)."""
    if not site.new_music_share:
        NewMusic.objects.filter(site=site).delete()
        return 0
    since = time.time() - NEW_DAYS * 86400
    bp, ba = _blocked_for(site.group)
    total = 0
    for pl in site_playlists(site):
        size = pl.items.count()
        share = site.new_music_share
        count = min(200, max(5, round(size * share / max(1, 100 - share))))
        have = set(pl.items.values_list("track__path", flat=True))
        crit = _criteria(pl)
        crit["clean_only"] = crit.get("clean_only", True) or site.clean_only
        rows = [r for r in core.library_search(**crit, limit=count * 3, new_since=since, exclude_paths=have)
                if _ok(r, bp, ba)][:count]
        nm, _ = NewMusic.objects.get_or_create(site=site, playlist=pl)
        nm.tracks.set([core.track_for(r) for r in rows])
        nm.save()
        total += len(rows)
    NewMusic.objects.filter(site=site).exclude(playlist__in=site_playlists(site)).delete()
    return total


def nightly(log_fn=None):
    """Refresh every due playlist, then rebuild each venue's new-music picks."""
    say = log_fn or log.info
    swapped = 0
    for pl in Playlist.objects.exclude(refresh="off"):
        try:
            removed, added = refresh_playlist(pl)
            if added or removed:
                say(f"refreshed '{pl.name}': -{removed} +{added}")
                swapped += added
        except Exception as e:  # noqa: BLE001 — one bad playlist mustn't stop the rest
            say(f"refresh failed for '{pl.name}': {e}")
    fresh = 0
    for site in Site.objects.exclude(new_music_share=0):
        try:
            fresh += build_new_music(site)
        except Exception as e:  # noqa: BLE001
            say(f"new music failed for '{site.name}': {e}")
    return {"tracks_swapped": swapped, "new_music_picks": fresh}
