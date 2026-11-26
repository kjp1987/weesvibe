"""WEESvibe Studio endpoints: music/video library search with previews, building playlists track by
track, and one-step screen adverts. Org-scoped like the rest of WEESvibe."""
import json
import mimetypes
import os
import re

from django.contrib import messages as flash
from django.contrib.auth.decorators import login_required
from django.http import FileResponse, Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from accounts.scoping import sees_all
from .access import vscope, org_filter, access_for

from . import core
from .models import DAYS, Interrupt, Layout, MediaItem, PlaylistTrack, Region, Site, Widget
from .views import _editable_playlist, _groups_for, _playlists, _sites


# --- music library ----------------------------------------------------------------------------

@login_required
def library(request):
    kind = "video" if request.GET.get("kind") == "video" else "audio"
    try:
        genres, stats = core.library_genres(kind), core.library_stats()
    except Exception:  # noqa: BLE001
        genres, stats = [], {}
    return render(request, "vibe/library.html", {
        "kind": kind, "genres": genres, "stats": stats,
        "playlists": _playlists(request.user).filter(kind=kind).order_by("name"),
        "nav": "videos" if kind == "video" else "music"})


@login_required
def library_search(request):
    """JSON search over the WEES library (artist/title, genre, years, BPM, clean)."""
    g = request.GET
    kind = "video" if g.get("kind") == "video" else "audio"

    def num(k):
        try:
            return float(g[k]) if g.get(k) else None
        except ValueError:
            return None
    from . import artwork
    fields = ("id", "artist", "title", "genre", "year", "bpm", "duration", "clean", "video")
    try:
        if g.get("shuffle") == "1":
            rows = core.library_search(
                genres=[x for x in g.getlist("genre") if x], year_from=num("year_from"), year_to=num("year_to"),
                bpm_min=num("bpm_min"), bpm_max=num("bpm_max"), text=g.get("q", "").strip()[:80],
                clean_only=g.get("clean", "1") == "1", limit=min(200, int(g.get("per_page") or g.get("limit") or 50)),
                kind=kind, order="random")
            total, page, per = len(rows), 1, len(rows) or 1
        else:
            per = min(200, max(10, int(g.get("per_page") or 50)))
            page = max(1, int(g.get("page") or 1))
            rows, total = core.library_page(
                kind=kind, genres=[x for x in g.getlist("genre") if x], year_from=num("year_from"),
                year_to=num("year_to"), bpm_min=num("bpm_min"), bpm_max=num("bpm_max"),
                text=g.get("q", "").strip()[:80], clean_only=g.get("clean", "1") == "1",
                letter=g.get("letter", "")[:1], sort=g.get("sort", "artist"), page=page, per_page=per)
    except FileNotFoundError:
        return JsonResponse({"error": "The music library isn't available on this server."}, status=503)
    except ValueError:
        return JsonResponse({"error": "Bad page number."}, status=400)
    out = []
    for r in rows:
        d = {k: r[k] for k in fields}
        d["art"] = artwork.art_url(r["artist"], r["title"])
        out.append(d)
    return JsonResponse({"results": out, "total": total, "page": page, "per_page": per,
                         "pages": max(1, -(-total // per))})


@login_required
def library_preview(request, rid):
    """Stream a library track/video for previewing in the browser (only items in the WEES library DB)."""
    rows = core.library_rows([rid])
    if not rows or not os.path.isfile(rows[0]["path"]):
        raise Http404
    path = rows[0]["path"]
    ctype = mimetypes.guess_type(path)[0] or ("video/mp4" if rows[0]["video"] else "audio/mpeg")
    resp = FileResponse(open(path, "rb"), content_type=ctype)
    resp["Cache-Control"] = "private, max-age=3600"
    return resp


@login_required
@require_POST
def playlist_add(request, pk):
    """Add library items (by id) to a playlist. Videos only go in video playlists and vice versa."""
    pl = _editable_playlist(request.user, pk)
    try:
        ids = json.loads(request.body).get("ids") or []
    except ValueError:
        ids = request.POST.getlist("ids")
    rows = [r for r in core.library_rows(ids) if r["video"] == (pl.kind == "video")]
    added, pos = 0, pl.items.count()
    for r in rows:
        _, made = PlaylistTrack.objects.get_or_create(playlist=pl, track=core.track_for(r),
                                                      defaults={"position": pos, "pinned": True})
        if made:
            added, pos = added + 1, pos + 1
    pl.save(update_fields=["updated_at"])
    return JsonResponse({"added": added, "skipped": len(ids) - added, "total": pl.items.count()})


@login_required
@require_POST
def playlist_order(request, pk):
    pl = _editable_playlist(request.user, pk)
    try:
        order = [int(i) for i in json.loads(request.body).get("items", [])]
    except (ValueError, TypeError):
        return JsonResponse({"error": "bad data"}, status=400)
    for n, item_id in enumerate(order):
        pl.items.filter(pk=item_id).update(position=n)
    return JsonResponse({"ok": True})


# --- screen adverts (one step: media -> full-screen layout -> interrupt) -------------------------

@login_required
def adverts(request):
    """Screen adverts (images/videos shown every N minutes) and audio messages, in one place."""
    from .models import Message
    groups = _groups_for(request.user)
    if request.method == "POST":
        g = request.user.org if not sees_all(request.user) else groups.filter(pk=request.POST.get("group")).first()
        files = request.FILES.getlist("files")
        media_ids = request.POST.getlist("media")
        if not g:
            flash.error(request, "Pick a customer.")
            return redirect("vibe:adverts")
        items = [MediaItem.objects.create(group=g, name=f.name.rsplit(".", 1)[0][:160], file=f,
                                          kind=MediaItem.kind_for(f.name), size=f.size) for f in files]
        items += list(MediaItem.objects.filter(group=g, pk__in=media_ids))
        items = [m for m in items if m.kind in ("image", "video")]
        if not items:
            flash.error(request, "Upload or pick at least one image or video.")
            return redirect("vibe:adverts")
        name = request.POST.get("name") or items[0].name
        secs = max(5, min(300, int(request.POST.get("seconds") or 15)))
        lay = Layout.objects.create(group=g, name=f"Advert: {name}"[:120])
        r = Region.objects.create(layout=lay, name="Advert")
        for n, m in enumerate(items):
            Widget.objects.create(region=r, kind=m.kind, media=m, position=n,
                                  duration=0 if m.kind == "video" else secs, options={"fit": "contain"})
        irq = Interrupt.objects.create(
            group=g, name=name[:120], layout=lay, every_minutes=max(1, int(request.POST.get("every") or 10)),
            seconds=secs * max(1, sum(1 for m in items if m.kind == "image")) + sum(30 for m in items if m.kind == "video"),
            days=[int(d) for d in request.POST.getlist("days")],
            start=request.POST.get("start") or None, end=request.POST.get("end") or None,
            starts_on=request.POST.get("starts_on") or None, ends_on=request.POST.get("ends_on") or None)
        sites = _sites(request.user).filter(group=g, pk__in=request.POST.getlist("sites"))
        irq.sites.set(sites)
        flash.success(request, f"Advert '{name}' is live — shows every {irq.every_minutes} min "
                               f"on {sites.count() or 'all'} venue(s).")
        return redirect("vibe:adverts")
    interrupts = vscope(request.user, Interrupt.objects.select_related("layout", "group").prefetch_related("sites"), "group")
    return render(request, "vibe/adverts.html", {
        "interrupts": interrupts, "groups": groups, "pick_group": sees_all(request.user),
        "media": vscope(request.user, MediaItem.objects.filter(kind__in=("image", "video")), "group")[:200],
        "sites": _sites(request.user), "days": DAYS,
        "messages_audio": vscope(request.user, Message.objects.select_related("group"), "group"),
        "nav": "adverts"})


@login_required
@require_POST
def advert_toggle(request, pk):
    irq = get_object_or_404(vscope(request.user, Interrupt.objects.all(), "group"), pk=pk)
    irq.active = not irq.active
    irq.save(update_fields=["active"])
    return redirect("vibe:adverts")


# --- now playing (every zone) + blocking songs ---------------------------------------------------

@login_required
def now_playing(request):
    from .models import Message
    from .views import player_summary
    sites = _sites(request.user).prefetch_related("players")
    zones = []
    for s in sites:
        msgs = list(Message.objects.filter(group=s.group, active=True)[:10])
        for p in s.players.all():
            zones.append({"site": s, "p": player_summary(p), "pk": p.pk, "messages": msgs})
    zones.sort(key=lambda z: (not z["p"]["online"], z["site"].name, z["p"]["name"]))
    return render(request, "vibe/now.html", {"zones": zones})


@login_required
@require_POST
def block(request):
    """Block a library track for the customer. From now playing (player=<id>) or a track id."""
    from .models import Blocked, Command, Player, Track
    track, group = None, None
    if request.POST.get("player"):
        p = get_object_or_404(vscope(request.user, Player.objects.select_related("site"), "site__group"),
                              pk=request.POST["player"])
        group = p.site.group
        np = (p.status or {}).get("now_playing") or {}
        if np.get("kind") in ("track", "video") and np.get("id"):
            track = Track.objects.filter(pk=np["id"]).first()
    elif request.POST.get("track"):
        track = get_object_or_404(Track, pk=request.POST["track"])
        group = (request.user.org if not sees_all(request.user)
                 else _groups_for(request.user).filter(pk=request.POST.get("group")).first())
    if not (track and group):
        return JsonResponse({"error": "Nothing to block (is a song playing?)."}, status=400)
    if request.POST.get("what") == "artist" and track.artist.strip():
        Blocked.objects.get_or_create(group=group, artist=track.artist.strip(), track=None,
                                      defaults={"created_by": request.user})
        hit = lambda np: track.artist.strip().lower() in str(np.get("artist") or "").lower()  # noqa: E731
        for p in Player.objects.filter(site__group=group):
            if hit((p.status or {}).get("now_playing") or {}):
                Command.objects.create(player=p, kind="skip", created_by=request.user)
        return JsonResponse({"blocked": f"artist {track.artist}", "skipped": 0})
    Blocked.objects.get_or_create(group=group, track=track, defaults={"created_by": request.user})
    # Skip it straight away wherever it's playing for this customer.
    skipped = 0
    for p in Player.objects.filter(site__group=group):
        np = (p.status or {}).get("now_playing") or {}
        if np.get("id") == track.pk:
            Command.objects.create(player=p, kind="skip", created_by=request.user)
            skipped += 1
    return JsonResponse({"blocked": str(track), "skipped": skipped})


@login_required
def blocked(request):
    from .models import Blocked
    rows = vscope(request.user, Blocked.objects.select_related("track", "group", "created_by"), "group")
    if request.method == "POST":
        rows.filter(pk=request.POST.get("unblock")).delete()
        flash.success(request, "Unblocked — it can play again.")
        return redirect("vibe:blocked")
    return render(request, "vibe/blocked.html", {"rows": rows})


ART_NAME = re.compile(r"^[0-9a-f]{20}(_t)?\.jpg$")


@login_required
def art_file(request, name):
    """Album/track art from the art store (see artwork.py)."""
    from . import artwork
    if not ART_NAME.match(name):
        raise Http404
    path = os.path.join(artwork.ART_DIR, name[:2], name)
    if not os.path.isfile(path):
        raise Http404
    resp = FileResponse(open(path, "rb"), content_type="image/jpeg")
    resp["Cache-Control"] = "private, max-age=604800"
    return resp
