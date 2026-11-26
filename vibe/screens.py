"""WEESvibe screens (Xibo-style): media library, streams, layouts with zones + widgets, preview,
campaigns (layout rotations) and interrupts. Org-scoped like the rest of WEESvibe."""
import json

from django import forms
from django.contrib import messages as flash
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db.models import Count, Q
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.html import json_script
from django.views.decorators.clickjacking import xframe_options_sameorigin
from django.views.decorators.http import require_POST

from accounts.scoping import sees_all
from .access import vscope, org_filter, access_for

from . import core
from .api import WEB_DIR, WEB_FILES
from .models import DAYS, Campaign, CampaignItem, Interrupt, Layout, MediaItem, Region, StreamSource, Widget
from .views import _group_field, _groups_for, _sites


def _mine(user, model):
    return vscope(user, model.objects.all(), "group")


def _layout(user, pk):
    return get_object_or_404(_mine(user, Layout).select_related("group"), pk=pk)


def _pick_group(request):
    """The customer a new item belongs to: the user's org, or the one a WEES staff member picked."""
    if not sees_all(request.user):
        return request.user.org
    return _groups_for(request.user).filter(pk=request.POST.get("group")).first()


# --- media library -------------------------------------------------------------------------

@login_required
def media(request):
    if request.method == "POST":
        g = _pick_group(request)
        files = request.FILES.getlist("files")
        if not g or not files:
            flash.error(request, "Pick a customer and at least one file.")
        for f in files if g else []:
            MediaItem.objects.create(group=g, name=f.name.rsplit(".", 1)[0][:160], file=f,
                                     kind=MediaItem.kind_for(f.name), size=f.size)
        if g and files:
            flash.success(request, f"Uploaded {len(files)} file(s).")
        return redirect("vibe:media")
    items = _mine(request.user, MediaItem).select_related("group")
    return render(request, "vibe/media.html", {"items": items, "groups": _groups_for(request.user),
                                               "pick_group": sees_all(request.user)})


@login_required
@require_POST
def media_delete(request, pk):
    m = get_object_or_404(_mine(request.user, MediaItem), pk=pk)
    m.file.delete(save=False)
    m.delete()
    flash.success(request, "Deleted.")
    return redirect("vibe:media")


@login_required
def media_file(request, pk):
    """Serve a media library file to signed-in users of its customer (WSS has no public /media/)."""
    m = get_object_or_404(_mine(request.user, MediaItem), pk=pk)
    try:
        return FileResponse(m.file.open("rb"))
    except (OSError, ValueError):
        raise Http404


# --- live streams --------------------------------------------------------------------------

class StreamForm(forms.ModelForm):
    class Meta:
        model = StreamSource
        fields = ["group", "name", "kind", "url"]

    def __init__(self, *a, user=None, **kw):
        super().__init__(*a, **kw)
        self.fields["group"].queryset = _groups_for(user)
        self.fields["group"].required = sees_all(user)
        self.fields["group"].label = "Customer"
        if sees_all(user):
            self.fields["group"].required = False
            self.fields["group"].help_text = "Blank = a WEES stream every customer can use."


def _streams(user):
    qs = StreamSource.objects.select_related("group")
    return qs if sees_all(user) else qs.filter(Q(group__isnull=True) | Q(group_id__in=user.scope_group_ids))


@login_required
def streams(request):
    form = StreamForm(request.POST or None, user=request.user)
    if request.method == "POST" and form.is_valid():
        st = form.save(commit=False)
        if not sees_all(request.user):
            st.group = request.user.org
        st.save()
        flash.success(request, f"Added stream {st.name}.")
        return redirect("vibe:streams")
    return render(request, "vibe/streams.html", {"items": _streams(request.user), "form": form})


@login_required
@require_POST
def stream_delete(request, pk):
    st = get_object_or_404(_streams(request.user), pk=pk)
    if st.group_id is None and not sees_all(request.user):
        raise PermissionDenied
    st.delete()
    return redirect("vibe:streams")


# --- layouts ---------------------------------------------------------------------------------

TEMPLATES = {
    "full": [("Main", 0, 0, 100, 100)],
    "sidebar": [("Main", 0, 0, 72, 88), ("Side", 72, 0, 28, 88), ("Ticker", 0, 88, 100, 12)],
    "l-shape": [("Main", 0, 0, 75, 80), ("Side", 75, 0, 25, 80), ("Bottom", 0, 80, 100, 20)],
    "split": [("Left", 0, 0, 50, 100), ("Right", 50, 0, 50, 100)],
}


@login_required
def layouts(request):
    if request.method == "POST":
        g = _pick_group(request)
        if g and request.POST.get("name"):
            lay = Layout.objects.create(group=g, name=request.POST["name"])
            for i, (n, l, t, w, h) in enumerate(TEMPLATES.get(request.POST.get("template"), TEMPLATES["full"])):
                Region.objects.create(layout=lay, name=n, left=l, top=t, width=w, height=h, z=i)
            return redirect("vibe:layout", lay.pk)
        flash.error(request, "Give the layout a name (and a customer).")
    items = _mine(request.user, Layout).select_related("group").annotate(n=Count("regions"))
    return render(request, "vibe/layouts.html", {"items": items, "groups": _groups_for(request.user),
                                                 "pick_group": sees_all(request.user),
                                                 "campaigns": _mine(request.user, Campaign).select_related("group")
                                                 .annotate(n=Count("items")),
                                                 "interrupts": _mine(request.user, Interrupt).select_related("layout", "group")})


WIDGET_FIELDS = ["text", "color", "background", "size", "align", "speed", "url", "place", "target", "label",
                 "done_text", "format", "fit"]
WIDGET_FLAGS = ["bold", "show_date", "loop", "audio"]


def _widget_options(post, existing=None):
    o = dict(existing or {})
    for f in WIDGET_FIELDS:
        if f in post:
            v = post.get(f, "").strip()
            if f in ("size", "speed"):
                try:
                    v = float(v) if v else None
                except ValueError:
                    v = None
            if v in ("", None):
                o.pop(f, None)
            else:
                o[f] = v
    for f in WIDGET_FLAGS:
        if f + "_present" in post:
            o[f] = post.get(f) == "on"
    return o


@login_required
def layout(request, pk):
    lay = _layout(request.user, pk)
    if request.method == "POST":
        act = request.POST.get("action")
        if act == "settings":
            lay.name = request.POST.get("name") or lay.name
            lay.background = request.POST.get("background") or lay.background
            bg = request.POST.get("background_media")
            lay.background_media = MediaItem.objects.filter(group=lay.group, pk=bg, kind="image").first() if bg else None
            lay.save()
        elif act == "add_region":
            Region.objects.create(layout=lay, name=request.POST.get("name") or "Zone", left=10, top=10, width=40,
                                  height=40, z=lay.regions.count())
        elif act == "delete_region":
            lay.regions.filter(pk=request.POST.get("region")).delete()
        elif act == "add_widget":
            r = get_object_or_404(lay.regions, pk=request.POST.get("region"))
            kind = request.POST.get("kind")
            if kind not in dict(Widget.KINDS):
                raise PermissionDenied
            w = Widget(region=r, kind=kind, position=r.widgets.count(),
                       duration=max(0, int(request.POST.get("duration") or 10)),
                       options=_widget_options(request.POST))
            if request.POST.get("media"):
                w.media = MediaItem.objects.filter(group=lay.group, pk=request.POST["media"]).first()
            if request.POST.get("stream"):
                w.stream = _streams(request.user).filter(pk=request.POST["stream"]).first()
            if kind == "weather" and w.options.get("place"):
                try:
                    g = core.geocode(w.options["place"])
                    if g:
                        w.options.update({"lat": g[0], "lon": g[1], "place": g[2]})
                    else:
                        flash.error(request, f"Couldn't find '{w.options['place']}' — try a town or postcode.")
                except Exception:  # noqa: BLE001
                    flash.error(request, "Weather lookup failed — try again later.")
            w.save()
        elif act == "delete_widget":
            Widget.objects.filter(region__layout=lay, pk=request.POST.get("widget")).delete()
        elif act in ("up", "down"):
            w = get_object_or_404(Widget.objects.filter(region__layout=lay), pk=request.POST.get("widget"))
            sibs = list(w.region.widgets.all())
            i = sibs.index(w)
            j = i - 1 if act == "up" else i + 1
            if 0 <= j < len(sibs):
                sibs[i], sibs[j] = sibs[j], sibs[i]
                for n, x in enumerate(sibs):
                    Widget.objects.filter(pk=x.pk).update(position=n)
        lay.save(update_fields=["updated_at"])
        return redirect("vibe:layout", lay.pk)
    regions = lay.regions.prefetch_related("widgets__media", "widgets__stream")
    return render(request, "vibe/layout.html", {
        "lay": lay, "regions": regions, "kinds": Widget.KINDS,
        "media": MediaItem.objects.filter(group=lay.group),
        "streams": _streams(request.user).filter(kind="video"),
        "regions_json": json.dumps([{"id": r.pk, "name": r.name, "left": r.left, "top": r.top, "width": r.width,
                                     "height": r.height, "z": r.z} for r in regions]),
    })


@login_required
@require_POST
def layout_regions(request, pk):
    """Save zone positions from the drag/resize designer (JSON)."""
    lay = _layout(request.user, pk)
    try:
        rows = json.loads(request.body)["regions"]
    except (ValueError, KeyError):
        return JsonResponse({"error": "bad data"}, status=400)
    clamp = lambda v: max(0.0, min(100.0, round(float(v), 2)))  # noqa: E731
    for r in rows:
        Region.objects.filter(layout=lay, pk=r.get("id")).update(
            left=clamp(r["left"]), top=clamp(r["top"]),
            width=max(2.0, clamp(r["width"])), height=max(2.0, clamp(r["height"])), name=str(r.get("name", "Zone"))[:60])
    lay.save(update_fields=["updated_at"])
    return JsonResponse({"ok": True})


@login_required
@require_POST
def layout_delete(request, pk):
    _layout(request.user, pk).delete()
    flash.success(request, "Layout deleted.")
    return redirect("vibe:layouts")


@login_required
@xframe_options_sameorigin
def layout_preview(request, pk):
    """The real renderer (same JS as the box) showing this layout. Loaded in a sandboxed iframe."""
    lay = _layout(request.user, pk)
    media = {}
    data = core.layout_json(lay, media=media, url_for=lambda m: reverse("vibe:media_file", args=[m.pk]))
    widgets = {}
    for w in Widget.objects.filter(region__layout=lay, kind__in=("weather", "rss")):
        try:
            o = w.options or {}
            if w.kind == "weather" and o.get("lat"):
                widgets[str(w.pk)] = core.weather(o["lat"], o["lon"])
            elif w.kind == "rss" and o.get("url"):
                widgets[str(w.pk)] = {"items": core.rss_items(o["url"])}
        except Exception:  # noqa: BLE001
            pass
    state = {"layout": data, "media": media, "data": widgets,
             "nowplaying": {"title": "Song title", "artist": "Artist name"}}
    html = (WEB_DIR / "screen.html").read_text()
    for f in ("hls.min.js", "screen.js"):
        html = html.replace(f'src="{f}"', f'src="{reverse("vibe:screen_file", args=[f])}"')
    html = html.replace("<body>", "<body>" + json_script(state, "vibe-preview"), 1)
    return HttpResponse(html)


@login_required
def screen_file(request, name):
    """The renderer's JS for WSS previews."""
    if name not in WEB_FILES or name.endswith(".html"):
        raise Http404
    return FileResponse(open(WEB_DIR / name, "rb"), content_type="application/javascript")


# --- campaigns ---------------------------------------------------------------------------------

@login_required
def campaign(request, pk=None):
    c = get_object_or_404(_mine(request.user, Campaign), pk=pk) if pk else None
    if request.method == "POST":
        act = request.POST.get("action")
        if c is None:
            g = _pick_group(request)
            if not g or not request.POST.get("name"):
                flash.error(request, "Give the campaign a name (and a customer).")
                return redirect("vibe:layouts")
            c = Campaign.objects.create(group=g, name=request.POST["name"])
        elif act == "add":
            lay = get_object_or_404(Layout.objects.filter(group=c.group), pk=request.POST.get("layout"))
            CampaignItem.objects.create(campaign=c, layout=lay, position=c.items.count(),
                                        seconds=max(5, int(request.POST.get("seconds") or 60)))
        elif act == "remove":
            c.items.filter(pk=request.POST.get("item")).delete()
        elif act == "delete":
            c.delete()
            return redirect("vibe:layouts")
        return redirect("vibe:campaign", c.pk)
    return render(request, "vibe/campaign.html", {"c": c, "items": c.items.select_related("layout"),
                                                  "layouts": Layout.objects.filter(group=c.group)})


# --- interrupts ----------------------------------------------------------------------------------

class InterruptForm(forms.ModelForm):
    days = forms.MultipleChoiceField(choices=DAYS, widget=forms.CheckboxSelectMultiple, required=False)

    class Meta:
        model = Interrupt
        fields = ["group", "name", "layout", "every_minutes", "seconds", "days", "start", "end", "starts_on",
                  "ends_on", "sites", "active"]
        widgets = {"start": forms.TimeInput(attrs={"type": "time"}), "end": forms.TimeInput(attrs={"type": "time"}),
                   "starts_on": forms.DateInput(attrs={"type": "date"}),
                   "ends_on": forms.DateInput(attrs={"type": "date"}), "sites": forms.CheckboxSelectMultiple}

    def __init__(self, *a, user=None, **kw):
        super().__init__(*a, **kw)
        self.fields["group"] = _group_field(user)
        self.fields["layout"].queryset = _mine(user, Layout)
        self.fields["sites"].queryset = _sites(user)
        self.fields["sites"].required = False

    def clean_days(self):
        return [int(d) for d in self.cleaned_data.get("days") or []]

    def clean(self):
        d = super().clean()
        g = d.get("group")
        if g and d.get("layout") and d["layout"].group_id != g.pk:
            self.add_error("layout", "Pick a layout belonging to the chosen customer.")
        if g and any(s.group_id != g.pk for s in d.get("sites") or []):
            self.add_error("sites", "Pick venues belonging to the chosen customer.")
        return d


@login_required
def interrupt_edit(request, pk=None):
    i = get_object_or_404(_mine(request.user, Interrupt), pk=pk) if pk else None
    form = InterruptForm(request.POST or None, instance=i, user=request.user)
    if not sees_all(request.user) and not i:
        form.fields["group"].initial = request.user.org_id
    if request.method == "POST":
        if request.POST.get("delete") and i:
            i.delete()
            return redirect("vibe:layouts")
        if form.is_valid():
            form.save()
            flash.success(request, "Interrupt saved.")
            return redirect("vibe:layouts")
    return render(request, "vibe/form.html", {"form": form, "title": "Screen interrupt", "back": "vibe:layouts",
                                              "can_delete": bool(i)})
