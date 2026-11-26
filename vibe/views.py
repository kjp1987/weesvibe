"""WEESvibe web pages: estate dashboard, sites, players, playlists, messages, screens.

Customers (org-scoped users) see and run only their own venues; WEES staff see all.
Curated playlists (no group) are WEES-made and only WEES staff can change them."""
from datetime import timedelta

from django import forms
from django.contrib import messages as flash
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db.models import Count, Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from accounts.scoping import sees_all, visible_groups
from .access import vscope, org_filter, access_for

from . import core
from .models import (DAYS, Campaign, Command, Layout, Message, Play, Player, Playlist, Schedule, ScreenPlay, Site,
                     StreamSource)


# --- helpers ---------------------------------------------------------------------

def _sites(user):
    qs = vscope(user, Site.objects.select_related("group", "default_playlist"))
    ids = access_for(user).site_ids
    return qs.filter(pk__in=ids) if ids is not None else qs


def _site(user, pk):
    return get_object_or_404(_sites(user), pk=pk)


def _player(user, pk):
    return get_object_or_404(Player.objects.select_related("site").filter(site__in=_sites(user)), pk=pk)


def _playlists(user):
    qs = Playlist.objects.annotate(n=Count("items"))
    if not sees_all(user):
        qs = qs.filter(Q(group__isnull=True) | Q(group_id__in=user.scope_group_ids))
    return org_filter(user, qs)


def _editable_playlist(user, pk):
    pl = get_object_or_404(_playlists(user), pk=pk)
    if pl.group_id is None and not sees_all(user):
        raise PermissionDenied("WEES curated playlists can't be changed.")
    return pl


def _groups_for(user):
    qs = visible_groups(user).order_by("name")
    org = access_for(user).org_id
    return qs.filter(pk=org) if org else qs


def _group_field(user):
    return forms.ModelChoiceField(queryset=_groups_for(user), label="Customer")


def playlist_hours(pl):
    from django.core.cache import cache
    key = f"vibe:plhrs:{pl.pk}:{pl.updated_at.timestamp() if pl.updated_at else 0}"
    h = cache.get(key)
    if h is None:
        h = sum(pl.items.values_list("track__duration", flat=True)) / 3600
        cache.set(key, h, 600)
    return h


def player_summary(p, now=None):
    st = p.status or {}
    return {
        "id": p.pk, "name": p.name, "zone": p.zone, "online": p.online,
        "last_seen": p.last_seen.isoformat() if p.last_seen else None,
        "playing": st.get("now_playing") or {}, "volume": st.get("volume"),
        "state": st.get("state", "unknown") if p.online else "offline", "block": st.get("block"),
        "override": st.get("override"), "screen": st.get("screen"),
        "cache": st.get("cache") or {}, "errors": st.get("errors") or [],
        "temp": st.get("cpu_temp"), "version": p.version, "ip": p.ip,
    }


def site_summary(s, now=None):
    blk = core.current_block(s, now)
    players = [player_summary(p) for p in s.players.all()]
    # The card/headline shows an online, playing player first.
    players.sort(key=lambda p: (not p["online"], not (p["playing"] or {}).get("title")))
    alerts = []
    for p in players:
        if not p["online"]:
            alerts.append(f"{p['name']}: offline")
        elif p["state"] in ("stopped", "error"):
            alerts.append(f"{p['name']}: {p['state']}")
        for e in p["errors"][:2]:
            alerts.append(f"{p['name']}: {e}")
        if p["temp"] and p["temp"] >= 75:
            alerts.append(f"{p['name']}: running hot ({p['temp']}°C)")
    if not players:
        alerts.append("No player installed")
    for b in s.schedules.all():
        if b.active and b.playlist_id and not b.stream_id:
            hrs = playlist_hours(b.playlist)
            if hrs < 50:
                alerts.append(f"'{b}' has only {hrs:.0f} h of music — songs will repeat (aim for 50 h+)")
    return {"id": s.pk, "name": s.name, "group": s.group.name,
            "block": str(blk) if blk else None,
            "playlist": (blk.playlist.name if blk and blk.playlist else
                         (s.default_playlist.name if s.default_playlist and not blk else None)),
            "players": players, "alerts": alerts,
            "online": sum(1 for p in players if p["online"]), "total": len(players)}


# --- estate dashboard -------------------------------------------------------------

@login_required
def index(request):
    sites = list(_sites(request.user).prefetch_related("players", "schedules__playlist"))
    rows = [site_summary(s) for s in sites]
    return render(request, "vibe/index.html", {
        "rows": rows,
        "n_sites": len(rows),
        "n_players": sum(r["total"] for r in rows),
        "n_online": sum(r["online"] for r in rows),
        "n_alerts": sum(1 for r in rows if r["alerts"]),
    })


@login_required
def dashboard_json(request):
    sites = _sites(request.user).prefetch_related("players", "schedules__playlist")
    return JsonResponse({"sites": [site_summary(s) for s in sites], "at": timezone.now().isoformat()})


# --- sites ---------------------------------------------------------------------------

class SiteForm(forms.ModelForm):
    class Meta:
        model = Site
        fields = ["group", "name", "address", "timezone", "default_playlist", "default_volume", "clean_only",
                  "new_music_share", "download_start", "download_end", "notes"]
        widgets = {"download_start": forms.TimeInput(attrs={"type": "time"}),
                   "download_end": forms.TimeInput(attrs={"type": "time"})}

    def __init__(self, *a, user=None, **kw):
        super().__init__(*a, **kw)
        self.fields["group"] = _group_field(user)
        self.fields["default_playlist"].queryset = _playlists(user)
        self.fields["default_playlist"].required = False


def _live_game_info(request, run):
    """For the venue page: what's on, how players join, and (quizzes) the current question + answers."""
    from django.urls import reverse
    from .games import _public_state, public_url
    st = _public_state(run, request, host=True)
    info = {"state": st, "screen": public_url(request, reverse("vibe_api:game_screen", args=[run.token]))}
    if run.game.kind == "quiz":
        info["join"] = st.get("join")
    return info


@login_required
def site_edit(request, pk=None):
    site = _site(request.user, pk) if pk else None
    form = SiteForm(request.POST or None, instance=site, user=request.user)
    if not sees_all(request.user) and not site:
        form.fields["group"].initial = request.user.org_id
    if request.method == "POST" and form.is_valid():
        if site is None:
            from .licence import can_add
            ok, why = can_add(form.cleaned_data.get("group"), "venues")
            if ok:                                         # a new venue comes with one player
                ok, why = can_add(form.cleaned_data.get("group"), "players")
            if not ok:
                flash.error(request, why)
                return render(request, "vibe/site_form.html", {"form": form, "site": site})
        site = form.save()
        if not site.players.exists():
            Player.objects.create(site=site, name="Main")
        flash.success(request, f"Saved {site.name}.")
        return redirect("vibe:site", site.pk)
    return render(request, "vibe/site_form.html", {"form": form, "site": site})


class ScheduleForm(forms.ModelForm):
    days = forms.MultipleChoiceField(choices=DAYS, widget=forms.CheckboxSelectMultiple,
                                     initial=[d for d, _ in DAYS])

    class Meta:
        model = Schedule
        fields = ["name", "days", "start", "end", "playlist", "stream", "volume", "video_playlist", "video_share",
                  "layout", "campaign", "priority"]
        widgets = {"start": forms.TimeInput(attrs={"type": "time"}), "end": forms.TimeInput(attrs={"type": "time"})}

    def __init__(self, *a, site=None, user=None, **kw):
        super().__init__(*a, **kw)
        self.fields["playlist"].queryset = _playlists(user)
        g = site.group if site else None
        self.fields["layout"].queryset = Layout.objects.filter(group=g)
        self.fields["campaign"].queryset = Campaign.objects.filter(group=g)
        self.fields["stream"].queryset = StreamSource.objects.filter(kind="audio").filter(Q(group=g) | Q(group__isnull=True))
        self.fields["video_playlist"].queryset = _playlists(user).filter(kind="video")
        for f in ("layout", "campaign", "stream", "video_playlist"):
            self.fields[f].required = False

    def clean_video_share(self):
        return max(0, min(100, self.cleaned_data.get("video_share") or 0))

    def clean_days(self):
        return [int(d) for d in self.cleaned_data["days"]]

    def clean_volume(self):
        return max(0, min(100, self.cleaned_data["volume"]))


@login_required
def site(request, pk):
    s = _site(request.user, pk)
    if request.method == "POST" and request.POST.get("action") == "schedule":
        form = ScheduleForm(request.POST, site=s, user=request.user)
        if form.is_valid():
            b = form.save(commit=False)
            b.site = s
            b.save()
            flash.success(request, f"Added schedule block {b}.")
            return redirect("vibe:site", s.pk)
    else:
        form = ScheduleForm(site=s, user=request.user)
    week_ago = timezone.now() - timedelta(days=7)
    from .models import GameRun
    live_game = GameRun.objects.filter(site=s, active=True).select_related("game", "book").first()
    return render(request, "vibe/site.html", {
        "site": s, "summary": site_summary(s), "form": form, "live_game": live_game,
        "live_game_info": _live_game_info(request, live_game) if live_game else None,
        "schedules": s.schedules.select_related("playlist", "layout", "campaign", "stream", "video_playlist"),
        "layouts": Layout.objects.filter(group=s.group),
        "listen_ready": core.listen_info(s.players.first()) is not None if s.players.exists() else False,
        "shots": [p for p in s.players.all() if p.screenshot],
        "players": s.players.all(),
        "playlists": _playlists(request.user),
        "site_messages": Message.objects.filter(group=s.group, active=True).filter(
            Q(sites=s) | Q(sites__isnull=True)).distinct(),
        "plays": Play.objects.filter(player__site=s).select_related("player")[:40],
        "plays_week": Play.objects.filter(player__site=s, started_at__gte=week_ago).count(),
        "commands": Command.objects.filter(player__site=s).select_related("player", "created_by")[:15],
        "days": dict(DAYS),
    })


@login_required
def site_json(request, pk):
    s = _site(request.user, pk)
    return JsonResponse({"site": site_summary(s),
                         "plays": [{"title": p.title, "artist": p.artist, "kind": p.kind,
                                    "player": p.player.name, "at": p.started_at.isoformat()}
                                   for p in Play.objects.filter(player__site=s).select_related("player")[:15]]})


@login_required
@require_POST
def schedule_delete(request, pk):
    b = get_object_or_404(vscope(request.user, Schedule.objects.all(), "site__group"), pk=pk)
    site_pk = b.site_id
    b.delete()
    flash.success(request, "Schedule block removed.")
    return redirect("vibe:site", site_pk)


# --- players + remote control -----------------------------------------------------------

@login_required
@require_POST
def player_new(request, site_pk):
    s = _site(request.user, site_pk)
    from .licence import can_add
    ok, why = can_add(s.group, "players")
    if not ok:
        flash.error(request, why)
        return redirect("vibe:site", s.pk)
    p = Player.objects.create(site=s, name=request.POST.get("name") or f"Player {s.players.count() + 1}",
                              zone=request.POST.get("zone", ""))
    flash.success(request, f"Added {p.name}. Run its install command on the Raspberry Pi.")
    return redirect("vibe:site", s.pk)


@login_required
@require_POST
def player_token(request, pk):
    p = _player(request.user, pk)
    p.regen_token()
    flash.success(request, f"New token for {p.name}. Reinstall the box with the new install command.")
    return redirect("vibe:site", p.site_id)


@login_required
@require_POST
def player_delete(request, pk):
    p = _player(request.user, pk)
    site_pk = p.site_id
    p.delete()
    flash.success(request, "Player removed.")
    return redirect("vibe:site", site_pk)


@login_required
@require_POST
def control(request, site_pk):
    """Queue a command for one player (player=<id>) or every player at the site."""
    s = _site(request.user, site_pk)
    kind = request.POST.get("kind", "")
    if kind not in dict(Command.KINDS):
        raise PermissionDenied("Unknown command.")
    players = s.players.all()
    if request.POST.get("player"):
        players = players.filter(pk=request.POST["player"])
    args = {}
    if kind == "volume":
        args["volume"] = max(0, min(100, int(request.POST.get("volume", 50))))
    elif kind == "override":
        pl = get_object_or_404(_playlists(request.user), pk=request.POST.get("playlist"))
        args = {"playlist": pl.pk, "hours": max(0.25, min(24, float(request.POST.get("hours", 2))))}
    elif kind == "message":
        m = get_object_or_404(Message.objects.filter(group=s.group), pk=request.POST.get("message"))
        args["message"] = m.pk
    elif kind == "takeover":
        lay = get_object_or_404(Layout.objects.filter(group=s.group), pk=request.POST.get("layout"))
        args = {"layout": lay.pk, "minutes": max(1, min(24 * 60, int(request.POST.get("minutes", 10))))}
    for p in players:
        Command.objects.create(player=p, kind=kind, args=args, created_by=request.user)
    if request.headers.get("x-requested-with") == "fetch":
        return JsonResponse({"queued": players.count()})
    flash.success(request, f"Sent '{dict(Command.KINDS)[kind]}' to {players.count()} player(s).")
    return redirect("vibe:site", s.pk)


# --- playlists --------------------------------------------------------------------------

@login_required
def playlists(request):
    return render(request, "vibe/playlists.html", {"playlists": _playlists(request.user).select_related("group")})


@login_required
def playlist_build(request, pk=None):
    """Build (or rebuild) a playlist from the WEES library by genre / years / BPM."""
    pl = _editable_playlist(request.user, pk) if pk else None
    crit = dict(pl.criteria) if pl else {}
    kind = (pl.kind if pl else None) or ("video" if (request.POST.get("kind") or request.GET.get("kind")) == "video" else "audio")
    if request.method == "POST":
        crit = {
            "kind": kind,
            "genres": [g for g in request.POST.getlist("genres") if g],
            "year_from": request.POST.get("year_from") or None, "year_to": request.POST.get("year_to") or None,
            "bpm_min": request.POST.get("bpm_min") or None, "bpm_max": request.POST.get("bpm_max") or None,
            "text": request.POST.get("text", "").strip(),
            "clean_only": request.POST.get("clean_only") == "on",
            "limit": max(10, min(1000, int(request.POST.get("limit") or (60 if kind == "video" else 200)))),
        }
        try:
            rows = core.library_search(**crit)
        except FileNotFoundError as e:
            flash.error(request, str(e))
            rows = []
        if request.POST.get("save") and rows:
            if pl is None:
                group = None
                if not sees_all(request.user):
                    group = request.user.org
                elif request.POST.get("group"):
                    group = visible_groups(request.user).filter(pk=request.POST["group"]).first()
                pl = Playlist(group=group, kind=kind)
            pl.name = request.POST.get("name") or pl.name or "New playlist"
            if request.POST.get("refresh") in dict(Playlist.REFRESH):
                pl.refresh = request.POST["refresh"]
            pl.description = request.POST.get("description", "")
            pl.criteria = crit
            pl.save()
            n = core.fill_playlist(pl, rows)
            flash.success(request, f"Saved '{pl.name}' with {n} tracks.")
            return redirect("vibe:playlist", pl.pk)
        return render(request, "vibe/playlist_build.html", {
            "pl": pl, "crit": crit, "rows": rows, "genres": core.library_genres(kind), "kind": kind,
            "groups": _groups_for(request.user) if sees_all(request.user) else None})
    try:
        genres = core.library_genres(kind)
    except Exception:  # noqa: BLE001
        genres = []
    crit.setdefault("clean_only", True)
    crit.setdefault("limit", 60 if kind == "video" else 200)
    return render(request, "vibe/playlist_build.html", {
        "pl": pl, "crit": crit, "rows": None, "genres": genres, "kind": kind,
        "groups": _groups_for(request.user) if sees_all(request.user) else None})


@login_required
def playlist(request, pk):
    pl = get_object_or_404(_playlists(request.user), pk=pk)
    if request.method == "POST":
        pl = _editable_playlist(request.user, pk)
        if request.POST.get("action") == "refresh_settings":
            if request.POST.get("refresh") in dict(Playlist.REFRESH):
                pl.refresh = request.POST["refresh"]
            pl.refresh_pct = max(5, min(100, int(request.POST.get("refresh_pct") or 20)))
            pl.save(update_fields=["refresh", "refresh_pct", "updated_at"])
            flash.success(request, "Refresh settings saved.")
        elif request.POST.get("action") == "refresh_now":
            from .refresh import refresh_playlist
            removed, added = refresh_playlist(pl, force=True)
            flash.success(request, f"Refreshed: {removed} out, {added} in." if added or removed
                          else "Nothing to refresh — this playlist wasn't built from library filters.")
        elif request.POST.get("action") == "pin":
            it = pl.items.filter(pk=request.POST.get("item")).first()
            if it:
                it.pinned = not it.pinned
                it.save(update_fields=["pinned"])
        return redirect("vibe:playlist", pl.pk)
    items = pl.items.select_related("track")
    total = sum(i.track.duration or 0 for i in items)
    return render(request, "vibe/playlist.html", {
        "pl": pl, "items": items, "hours": round(total / 3600, 1), "refresh_choices": Playlist.REFRESH,
        "pinned": sum(1 for i in items if i.pinned),
        "can_edit": pl.group_id is not None or sees_all(request.user)})


@login_required
@require_POST
def playlist_delete(request, pk):
    pl = _editable_playlist(request.user, pk)
    pl.delete()
    flash.success(request, "Playlist deleted.")
    return redirect("vibe:playlists")


@login_required
@require_POST
def playlist_remove_track(request, pk, item_pk):
    pl = _editable_playlist(request.user, pk)
    pl.items.filter(pk=item_pk).delete()
    return redirect("vibe:playlist", pl.pk)


# --- messages (adverts / announcements) -------------------------------------------------

class MessageForm(forms.ModelForm):
    days = forms.MultipleChoiceField(choices=DAYS, widget=forms.CheckboxSelectMultiple, required=False)

    class Meta:
        model = Message
        fields = ["group", "name", "audio", "every_songs", "days", "start", "end", "starts_on", "ends_on",
                  "sites", "active"]
        widgets = {"start": forms.TimeInput(attrs={"type": "time"}), "end": forms.TimeInput(attrs={"type": "time"}),
                   "starts_on": forms.DateInput(attrs={"type": "date"}),
                   "ends_on": forms.DateInput(attrs={"type": "date"}),
                   "sites": forms.CheckboxSelectMultiple}

    def __init__(self, *a, user=None, **kw):
        super().__init__(*a, **kw)
        self.fields["group"] = _group_field(user)
        self.fields["sites"].queryset = _sites(user)
        self.fields["sites"].required = False

    def clean_days(self):
        return [int(d) for d in self.cleaned_data.get("days") or []]

    def clean(self):
        data = super().clean()
        g = data.get("group")
        if g and any(s.group_id != g.pk for s in data.get("sites") or []):
            self.add_error("sites", "Pick sites belonging to the chosen customer.")
        return data


@login_required
def messages_list(request):
    qs = vscope(request.user, Message.objects.select_related("group").prefetch_related("sites"), "group")
    return render(request, "vibe/messages.html", {"items": qs})


@login_required
def message_edit(request, pk=None):
    m = get_object_or_404(vscope(request.user, Message.objects.all(), "group"), pk=pk) if pk else None
    form = MessageForm(request.POST or None, request.FILES or None, instance=m, user=request.user)
    if not sees_all(request.user) and not m:
        form.fields["group"].initial = request.user.org_id
    if request.method == "POST" and form.is_valid():
        m = form.save()
        flash.success(request, f"Saved message '{m.name}'.")
        return redirect("vibe:messages")
    return render(request, "vibe/form.html", {"form": form, "title": "Message / advert" + (f" · {m.name}" if m else ""),
                                              "multipart": True, "back": "vibe:messages"})


@login_required
@require_POST
def message_delete(request, pk):
    get_object_or_404(vscope(request.user, Message.objects.all(), "group"), pk=pk).delete()
    flash.success(request, "Message deleted.")
    return redirect("vibe:messages")


# --- watch the screen live / listen in / proof of play ---------------------------------------

@login_required
@require_POST
def live(request, pk):
    """Start/stop 'watch live' (screenshots every few seconds) or 'listen in' (audio to Icecast)."""
    p = _player(request.user, pk)
    what, on = request.POST.get("what"), request.POST.get("on") == "1"
    until = timezone.now() + timedelta(minutes=10 if what == "watch" else 15) if on else None
    if what == "watch":
        p.watch_until = until
        p.save(update_fields=["watch_until"])
        if on:
            Command.objects.create(player=p, kind="screenshot", created_by=request.user)
    elif what == "listen":
        info = core.listen_info(p)
        if on and not info:
            return JsonResponse({"error": "Listen-in isn't set up on this server yet (no Icecast configured)."}, status=400)
        p.listen_until = until
        p.save(update_fields=["listen_until"])
        return JsonResponse({"url": info["url"] if info else None, "until": until.isoformat() if until else None})
    return JsonResponse({"ok": True, "until": until.isoformat() if until else None})


@login_required
def shot_file(request, pk):
    """The player's latest screenshot (signed-in users of its customer only)."""
    from django.http import FileResponse, Http404
    p = _player(request.user, pk)
    if not p.screenshot:
        raise Http404
    resp = FileResponse(p.screenshot.open("rb"), content_type="image/jpeg")
    resp["Cache-Control"] = "no-store"
    return resp


@login_required
def message_file(request, pk):
    from django.http import FileResponse, Http404
    m = get_object_or_404(vscope(request.user, Message.objects.all(), "group"), pk=pk)
    try:
        return FileResponse(m.audio.open("rb"))
    except (OSError, ValueError):
        raise Http404


@login_required
def shot(request, pk):
    """Latest screenshot URL + time for the live view (polled by the venue page)."""
    p = _player(request.user, pk)
    from django.urls import reverse
    return JsonResponse({"url": reverse("vibe:shot_file", args=[p.pk]) if p.screenshot else None,
                         "at": p.screenshot_at.isoformat() if p.screenshot_at else None,
                         "watching": bool(p.watch_until and p.watch_until > timezone.now())})


@login_required
def proof(request, pk):
    """Proof of play for a venue's screens (and music plays), last 7 days, with CSV export."""
    s = _site(request.user, pk)
    since = timezone.now() - timedelta(days=int(request.GET.get("days", 7)))
    rows = ScreenPlay.objects.filter(player__site=s, started_at__gte=since).select_related(
        "player", "layout", "widget", "media")
    if request.GET.get("csv"):
        import csv
        from django.http import HttpResponse
        resp = HttpResponse(content_type="text/csv")
        resp["Content-Disposition"] = f'attachment; filename="proof-of-play-{s.pk}.csv"'
        w = csv.writer(resp)
        w.writerow(["started", "seconds", "player", "layout", "widget", "media", "interrupt"])
        for r in rows.order_by("started_at"):
            w.writerow([r.started_at.isoformat(), r.seconds, r.player.name, r.layout.name if r.layout else "",
                        r.widget.get_kind_display() if r.widget else r.label, r.media.name if r.media else "",
                        "yes" if r.interrupt else ""])
        return resp
    by_media = rows.exclude(media=None).values("media__name").annotate(n=Count("id")).order_by("-n")[:20]
    return render(request, "vibe/proof.html", {"site": s, "rows": rows[:300], "by_media": by_media,
                                               "total": rows.count()})


# --- hardware / setup guide ---------------------------------------------------------------

@login_required
def setup(request):
    return render(request, "vibe/setup.html", {})


# --- WEESvibe Studio pages (full-page app) ------------------------------------------------------

@login_required
def venues(request):
    sites = list(_sites(request.user).prefetch_related("players", "schedules__playlist"))
    return render(request, "vibe/venues.html", {"rows": [site_summary(s) for s in sites]})


@login_required
def schedules(request):
    """Every venue's week at a glance: blocks drawn on a Mon–Sun, 24-hour grid."""
    sites = list(_sites(request.user).prefetch_related("schedules__playlist", "schedules__layout",
                                                      "schedules__campaign", "schedules__stream"))
    palette = ["#7c5cff", "#14b8a6", "#f59e0b", "#ef4444", "#3b82f6", "#ec4899", "#22c55e", "#a855f7"]
    venues_out = []
    for s in sites:
        blocks, colours = [], {}
        for b in s.schedules.all():
            key = b.playlist_id or (b.stream_id and f"s{b.stream_id}") or 0
            colours.setdefault(key, palette[len(colours) % len(palette)])
            start = b.start.hour * 60 + b.start.minute
            end = b.end.hour * 60 + b.end.minute
            spans = [(start, end)] if start < end else [(start, 24 * 60), (0, end)]
            for d in b.days or []:
                for i, (a, z) in enumerate(spans):
                    day = int(d) if i == 0 else (int(d) + 1) % 7
                    blocks.append({"day": day, "top": a / 14.4, "height": max(1.2, (z - a) / 14.4),
                                   "mix": b.video_share if b.video_playlist_id else 0,
                                   "label": b.name or (b.playlist.name if b.playlist else "Silence"),
                                   "music": (b.stream.name if b.stream else (b.playlist.name if b.playlist else "silence"))
                                            + (f" + {b.video_share}% videos" if b.video_playlist_id and b.video_share else ""),
                                   "screen": b.campaign.name if b.campaign else (b.layout.name if b.layout else ""),
                                   "time": f"{b.start:%H:%M}–{b.end:%H:%M}", "vol": b.volume,
                                   "colour": colours[key], "active": b.active})
        venues_out.append({"site": s, "blocks": blocks})
    return render(request, "vibe/schedules.html", {"venues": venues_out, "days": DAYS, "hours": range(0, 24, 3)})


@login_required
def history(request):
    """Everything played at every venue: music, music videos and messages."""
    plays = vscope(request.user, Play.objects.select_related("player__site"), "player__site__group")
    site_id = request.GET.get("site")
    if site_id:
        plays = plays.filter(player__site_id=site_id)
    kind = request.GET.get("kind")
    if kind in ("music", "message"):
        plays = plays.filter(kind=kind)
    since = timezone.now() - timedelta(days=int(request.GET.get("days", 7)))
    plays = plays.filter(started_at__gte=since)
    top = plays.filter(kind="music").values("title", "artist").annotate(n=Count("id")).order_by("-n")[:15]
    if request.GET.get("csv"):
        import csv
        from django.http import HttpResponse
        resp = HttpResponse(content_type="text/csv")
        resp["Content-Disposition"] = 'attachment; filename="weesvibe-play-history.csv"'
        w = csv.writer(resp)
        w.writerow(["played", "venue", "player", "type", "title", "artist"])
        for p in plays.order_by("started_at"):
            w.writerow([p.started_at.isoformat(), p.player.site.name, p.player.name, p.kind, p.title, p.artist])
        return resp
    return render(request, "vibe/history.html", {"plays": plays[:300], "total": plays.count(), "top": top,
                                                 "sites": _sites(request.user)})


@login_required
def proof_all(request):
    rows = vscope(request.user, ScreenPlay.objects.select_related("player__site", "layout", "media"), "player__site__group")
    since = timezone.now() - timedelta(days=int(request.GET.get("days", 7)))
    rows = rows.filter(started_at__gte=since)
    by_media = rows.exclude(media=None).values("media__name").annotate(n=Count("id")).order_by("-n")[:20]
    return render(request, "vibe/proof.html", {"site": None, "rows": rows[:300], "by_media": by_media,
                                               "total": rows.count()})
