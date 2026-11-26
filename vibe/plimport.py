"""Playlist import (Spotify / Deezer / M3U / pasted list) and the WEESvibe playlist ideas gallery."""
import json
import os

from django.contrib import messages as flash
from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect, render
from django.views.decorators.http import require_POST

from . import core, importer
from .access import access_for
from .models import Playlist
from .views import _editable_playlist

IDEAS_FILE = os.path.join(os.path.dirname(__file__), "playlist_ideas.json")


def _owner(request):
    """Org the new playlist belongs to: the customer's org; for WEES the org being viewed, else curated (all)."""
    a = access_for(request.user)
    if a.wees:
        return a.org          # None → WEES curated, every customer can use it
    return request.user.org


@login_required
def playlist_import(request):
    if request.method == "POST":
        kind = "video" if request.POST.get("kind") == "video" else "audio"
        link = request.POST.get("link", "").strip()
        try:
            src, name, rows = importer.read_source(
                url=link or None, text=request.POST.get("text") if not link else None,
                upload=request.FILES.get("file"))
        except importer.ImportProblem as e:
            flash.error(request, str(e))
            return redirect("vibe:playlist_import")
        if not rows:
            flash.error(request, "No songs found in that list.")
            return redirect("vibe:playlist_import")
        pl = Playlist(group=_owner(request), kind=kind,
                      name=(request.POST.get("name") or name or f"Imported {src.title()} playlist")[:120],
                      description=f"Imported from {src.title()}", shuffle=request.POST.get("shuffle") == "on")
        pl.source_sync = bool(link) and request.POST.get("sync") == "on" and src in ("spotify", "deezer", "m3u")
        pl.save()
        try:
            got, miss = importer.apply(pl, src, rows, source_url=link if link.startswith("http") else "")
        except importer.ImportProblem as e:
            pl.delete()
            flash.error(request, str(e))
            return redirect("vibe:playlist_import")
        flash.success(request, f"Made “{pl.name}”: {got} of {len(rows)} songs found in the WEES library"
                               + (f" — {miss} not in the library yet (listed below)." if miss else "."))
        return redirect("vibe:playlist", pl.pk)
    return render(request, "vibe/playlist_import.html", {})


@login_required
@require_POST
def playlist_resync(request, pk):
    pl = _editable_playlist(request.user, pk)
    if request.POST.get("action") == "unlink":
        pl.source_sync = False
        pl.save(update_fields=["source_sync"])
        flash.success(request, "Stopped syncing — the playlist stays as it is.")
        return redirect("vibe:playlist", pl.pk)
    if not pl.source_url:
        flash.error(request, "This playlist isn't linked to anything.")
        return redirect("vibe:playlist", pl.pk)
    try:
        src, _, rows = importer.read_source(url=pl.source_url)
        got, miss = importer.apply(pl, src, rows)
        flash.success(request, f"Synced: {got} of {len(rows)} songs in the library.")
    except importer.ImportProblem as e:
        flash.error(request, str(e))
    return redirect("vibe:playlist", pl.pk)


# --- ideas --------------------------------------------------------------------------------------------

def ideas():
    try:
        with open(IDEAS_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return []


@login_required
def playlist_ideas(request):
    items = ideas()
    venue = request.GET.get("venue", "")
    venues = sorted({v for i in items for v in i.get("venues", [])})
    if venue:
        items = [i for i in items if venue in i.get("venues", [])]
    have = set(Playlist.objects.filter(group=_owner(request)).values_list("criteria__idea", flat=True))
    return render(request, "vibe/playlist_ideas.html", {"ideas": items, "venues": venues, "venue": venue,
                                                        "have": have})


def build_idea(idea, group, video=False):
    """Make one playlist from an idea's recipe. Returns the Playlist (or None if the library has nothing)."""
    kind = "video" if video else "audio"
    crit = {"kind": kind, "genres": idea.get("video_genres" if video else "genres") or idea.get("genres") or [],
            "year_from": idea.get("year_from"), "year_to": idea.get("year_to"),
            "bpm_min": None if video else idea.get("bpm_min"), "bpm_max": None if video else idea.get("bpm_max"),
            "text": "", "clean_only": idea.get("clean_only", True),
            "limit": min(int(idea.get("size") or 150), 80) if video else int(idea.get("size") or 150)}
    rows = core.library_search(**crit)
    if len(rows) < crit["limit"] * 0.6 and crit["bpm_min"]:      # BPM tags too sparse for this mix: drop the tempo filter
        rows = core.library_search(**{**crit, "bpm_min": None, "bpm_max": None})
    if not rows:
        return None
    pl = Playlist.objects.create(group=group, kind=kind,
                                 name=(idea["name"] + (" — videos" if video else ""))[:120],
                                 description=idea.get("description", "")[:255],
                                 criteria={**crit, "idea": idea["slug"] + ("-video" if video else "")},
                                 refresh="weekly", refresh_pct=20, shuffle=True)
    core.fill_playlist(pl, rows)
    return pl


@login_required
@require_POST
def playlist_idea_build(request):
    by_slug = {i["slug"]: i for i in ideas()}
    slugs = request.POST.getlist("slug")
    group = _owner(request)
    made = []
    for s in slugs:
        idea = by_slug.get(s)
        if not idea:
            continue
        try:
            pl = build_idea(idea, group)
            if pl:
                made.append(pl)
            if idea.get("video") and request.POST.get("videos") == "on":
                v = build_idea(idea, group, video=True)
                if v:
                    made.append(v)
        except FileNotFoundError as e:
            flash.error(request, str(e))
            break
    if made:
        flash.success(request, f"Built {len(made)} playlist{'s' if len(made) != 1 else ''}: "
                               + ", ".join(p.name for p in made[:6]) + ("…" if len(made) > 6 else ""))
        return redirect("vibe:playlist", made[0].pk) if len(made) == 1 else redirect("vibe:playlists")
    flash.error(request, "Nothing built — the library had no matching songs.")
    return redirect("vibe:playlist_ideas")
