"""WEESvibe games: set up games + ticket books, print tickets, run a game at a venue from a phone,
and the full-screen TV view (served without login by an unguessable token, so the venue's Pi — or any
smart TV / laptop browser — can show it)."""
import io
import json

from django import forms
from django.contrib import messages as flash
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.clickjacking import xframe_options_exempt
from django.views.decorators.http import require_POST

from . import gamecore as G
from .access import access_for, org_filter, vscope
from .models import Command, Game, GameRun, Playlist, Site, TicketBook, Track
from .views import _playlists, _sites

MAX_PRINT = 600


def public_url(request, path):
    """Customer-facing links (QR codes, join links) use the public WEESvibe address when it's set."""
    from django.conf import settings
    base = (getattr(settings, "VIBE_PUBLIC_URL", "") or "").rstrip("/")
    return (base + path) if base else request.build_absolute_uri(path)


def _games(user):
    return org_filter(user, vscope(user, Game.objects.all(), "group"))


def _books(user):
    return org_filter(user, vscope(user, TicketBook.objects.select_related("game"), "group"))


def _runs(user):
    return GameRun.objects.filter(site__in=_sites(user)).select_related("game", "site", "book")


def _owner(request):
    a = access_for(request.user)
    return a.org if a.wees else request.user.org


# --- list -----------------------------------------------------------------------------------------------

@login_required
def games(request):
    return render(request, "vibe/games.html", {
        "games": _games(request.user),
        "books": _books(request.user)[:50],
        "live": _runs(request.user).filter(active=True),
        "recent": _runs(request.user).filter(active=False)[:15],
        "kinds": Game.KINDS, "sites": _sites(request.user)})


# --- game setup -----------------------------------------------------------------------------------------

class GameForm(forms.ModelForm):
    prize = forms.CharField(required=False, help_text="Shown on the screen, e.g. “£20 bar tab” or “Bottle of fizz”")
    theme = forms.ChoiceField(choices=[("neon", "Neon (dark)"), ("gold", "Gold & black"), ("classic", "Classic bingo hall"),
                                       ("pub", "Pub green")], initial="neon")
    segments = forms.CharField(required=False, widget=forms.Textarea(attrs={"rows": 8}),
                               help_text="Wheel: one per line — label | weight | colour (weight & colour optional). "
                                         "Higher weight = lands more often.")
    questions = forms.CharField(required=False, widget=forms.Textarea(attrs={"rows": 10}),
                                help_text="Quiz: one question per block — question on the first line, then answers; "
                                          "put * before the right one. Blank line between questions. "
                                          "Optional first line “seconds: 20”.")
    mode = forms.ChoiceField(required=False, choices=[("show", "TV show — two teams, rows of cards, freeze"),
                                                      ("gamble", "The Gamble — one player bets points on 7 cards"),
                                                      ("knockout", "Pub knockout — whole room stands, wrong sits down")],
                             label="Play Your Cards Right mode", initial="show")
    team_a = forms.CharField(required=False, initial="Team A", label="Team A name")
    team_b = forms.CharField(required=False, initial="Team B", label="Team B name")
    star_prize = forms.CharField(required=False, label="Star prize (Gamble, 4,000+ points)", initial="the star prize")
    pair_loses = forms.BooleanField(required=False, initial=True, label="Gamble: a pair loses the bet")
    playlist = forms.ModelChoiceField(queryset=Playlist.objects.none(), required=False,
                                      help_text="Music bingo: the songs (at least 40) — they play in the venue and get "
                                                "ticked off as they're heard.")

    class Meta:
        model = Game
        fields = ["kind", "name"]

    def __init__(self, *a, user=None, **kw):
        super().__init__(*a, **kw)
        self.fields["playlist"].queryset = _playlists(user).filter(kind="audio")
        c = (self.instance.config or {}) if self.instance.pk else {}
        self.initial.setdefault("prize", c.get("prize", ""))
        self.initial.setdefault("theme", c.get("theme", "neon"))
        segs = c.get("segments") or G.DEFAULT_WHEEL
        self.initial.setdefault("segments", "\n".join(f"{s['label']} | {s.get('weight', 1)} | {s.get('colour', '')}" for s in segs))
        qs = c.get("questions") or []
        self.initial.setdefault("questions", "\n\n".join(
            "\n".join([q["q"]] + [("*" if i == q.get("answer") else "") + o for i, o in enumerate(q.get("options", []))])
            for q in qs))
        if c.get("playlist"):
            self.initial.setdefault("playlist", c["playlist"])
        for k in ("mode", "team_a", "team_b", "star_prize", "pair_loses"):
            if k in c:
                self.initial[k] = c[k]

    def clean(self):
        d = super().clean()
        cfg = {"prize": d.get("prize", ""), "theme": d.get("theme", "neon")}
        if d.get("kind") == Game.WHEEL:
            segs = []
            for line in (d.get("segments") or "").splitlines():
                parts = [p.strip() for p in line.split("|")]
                if not parts[0]:
                    continue
                try:
                    w = float(parts[1]) if len(parts) > 1 and parts[1] else 1
                except ValueError:
                    w = 1
                segs.append({"label": parts[0][:40], "weight": w, "colour": (parts[2] if len(parts) > 2 else "")[:9]})
            if len(segs) < 2:
                self.add_error("segments", "A wheel needs at least two segments.")
            cfg["segments"] = segs
        if d.get("kind") == Game.QUIZ:
            text = d.get("questions") or ""
            secs = 20
            if text.lower().startswith("seconds:"):
                first, _, text = text.partition("\n")
                try:
                    secs = max(5, min(120, int(first.split(":", 1)[1])))
                except ValueError:
                    pass
            qs = []
            for block in [b for b in text.replace("\r", "").split("\n\n") if b.strip()]:
                lines = [x.strip() for x in block.split("\n") if x.strip()]
                opts = [x.lstrip("*").strip() for x in lines[1:]]
                ans = next((i for i, x in enumerate(lines[1:]) if x.startswith("*")), None)
                if len(opts) < 2 or ans is None:
                    self.add_error("questions", f"“{lines[0][:40]}”: give at least two answers and mark one with *.")
                    continue
                qs.append({"q": lines[0], "options": opts[:6], "answer": ans, "seconds": secs})
            if qs and not (self.instance.pk and (self.instance.config or {}).get("rounds")):
                cfg["questions"] = qs          # quick start; the quiz builder does rounds & every question type
        if d.get("kind") == Game.CARDSRIGHT:
            cfg.update(mode=d.get("mode") or "show", team_a=d.get("team_a") or "Team A", team_b=d.get("team_b") or "Team B",
                       star_prize=d.get("star_prize") or "the star prize", pair_loses=bool(d.get("pair_loses")),
                       cards=5, start_points=200, row_bonus=200, star_points=4000)
        if d.get("kind") == Game.MUSICBINGO:
            pl = d.get("playlist")
            if not pl or pl.items.count() < 40:
                self.add_error("playlist", "Pick a playlist with at least 40 songs.")
            else:
                cfg["playlist"] = pl.pk
        self.config = cfg
        return d


@login_required
def game_edit(request, pk=None):
    game = get_object_or_404(_games(request.user), pk=pk) if pk else None
    form = GameForm(request.POST or None, instance=game, user=request.user,
                    initial={"kind": request.GET.get("kind")} if not game else None)
    if request.method == "POST" and request.POST.get("delete") and game:
        game.delete()
        flash.success(request, "Game deleted.")
        return redirect("vibe:games")
    if request.method == "POST" and form.is_valid():
        g = form.save(commit=False)
        if not g.pk:
            g.group = _owner(request)
        g.config = {**(g.config or {}), **form.config}
        g.save()
        flash.success(request, f"Saved {g.name}.")
        if g.kind == Game.QUIZ:
            return redirect("vibe:quiz_builder", g.pk)
        return redirect("vibe:games")
    return render(request, "vibe/game_form.html", {"form": form, "game": game})


# --- ticket books ----------------------------------------------------------------------------------------

class BookForm(forms.ModelForm):
    class Meta:
        model = TicketBook
        fields = ["game", "name", "prefix", "first", "last", "price", "organiser", "footer"]
        labels = {"first": "First serial", "last": "Last serial"}

    def __init__(self, *a, user=None, **kw):
        super().__init__(*a, **kw)
        self.fields["game"].queryset = _games(user).filter(kind__in=[Game.BINGO90, Game.BINGO75, Game.MUSICBINGO, Game.RAFFLE])

    def clean(self):
        d = super().clean()
        if d.get("first") is not None and d.get("last") is not None:
            if d["last"] < d["first"]:
                self.add_error("last", "Last serial must be after the first.")
            elif d["last"] - d["first"] >= 100000:
                self.add_error("last", "Up to 100,000 tickets per book.")
        if d.get("prefix"):
            d["prefix"] = "".join(ch for ch in d["prefix"].upper() if ch.isalnum())[:8]
        return d


@login_required
def ticketbook_new(request):
    form = BookForm(request.POST or None, user=request.user, initial={"game": request.GET.get("game"), "first": 1,
                                                                        "last": 500, "footer": "Not transferable."})
    if request.method == "POST" and form.is_valid():
        b = form.save(commit=False)
        b.group = b.game.group or _owner(request)
        b.prefix = form.cleaned_data.get("prefix", "")
        if b.game.kind == Game.MUSICBINGO:
            pl = Playlist.objects.filter(pk=b.game.config.get("playlist")).first()
            b.pool = list(pl.items.order_by("position").values_list("track_id", flat=True)) if pl else []
            if len(b.pool) < 40:
                flash.error(request, "The music bingo playlist needs at least 40 songs.")
                return redirect("vibe:games")
        b.save()
        flash.success(request, f"Ticket book ready: {b.serial(b.first)} to {b.serial(b.last)} ({b.count:,} tickets).")
        return redirect("vibe:ticketbook", b.pk)
    return render(request, "vibe/form.html", {"form": form, "title": "New ticket book", "back": "vibe:games"})


def _ticket_ctx(book, n, called=()):
    grid = G.ticket(book, n)
    kind = book.game.kind
    called = set(called)
    titles = {}
    if kind == Game.MUSICBINGO:
        ids = [x for row in grid for x in row]
        titles = {t.pk: t for t in Track.objects.filter(pk__in=ids)}
        grid = [[{"id": x, "title": titles[x].title if x in titles else "?", "artist": titles[x].artist if x in titles else "",
                  "hit": x in called} for x in row] for row in grid]
    else:
        grid = [[{"n": v, "hit": (v in called) or v == 0} if v is not None else None for v in row] for row in grid]
    return {"serial": book.serial(n), "n": n, "grid": grid, "kind": kind}


@login_required
def ticketbook(request, pk):
    b = get_object_or_404(_books(request.user), pk=pk)
    sample = _ticket_ctx(b, b.first) if b.game.kind != Game.RAFFLE else None
    return render(request, "vibe/ticketbook.html", {"b": b, "sample": sample, "runs": b.runs.all()[:10],
                                                    "max_print": MAX_PRINT})


def _qr_svg(text):
    try:
        import segno
        buf = io.BytesIO()
        segno.make(text, error="m").save(buf, kind="svg", scale=2, border=0, xmldecl=False, svgns=True)
        return buf.getvalue().decode()
    except Exception:  # noqa: BLE001
        return ""


@login_required
def tickets_print(request, pk):
    b = get_object_or_404(_books(request.user), pk=pk)
    try:
        lo = max(b.first, int(request.GET.get("from") or b.first))
        hi = min(b.last, int(request.GET.get("to") or min(b.last, b.first + 59)))
    except ValueError:
        raise Http404
    if hi < lo:
        lo, hi = hi, lo
    if hi - lo + 1 > MAX_PRINT:
        hi = lo + MAX_PRINT - 1
        flash.info(request, f"Printing {MAX_PRINT} at a time — this batch ends at {b.serial(hi)}.")
    base = public_url(request, "")
    tickets = []
    for n in range(lo, hi + 1):
        t = _ticket_ctx(b, n) if b.game.kind != Game.RAFFLE else {"serial": b.serial(n), "n": n}
        t["qr"] = _qr_svg(f"{base}/api/vibe/ticket/{b.token}/{n}") if request.GET.get("qr", "1") == "1" else ""
        tickets.append(t)
    venue = b.group.name if b.group else "WEES"
    return render(request, "vibe/tickets_print.html", {"b": b, "tickets": tickets, "venue": venue, "lo": lo, "hi": hi,
                                                       "per_page": 10 if b.game.kind == Game.RAFFLE else 6})


def ticket_public(request, token, n):
    """What the QR code on a ticket opens: the ticket on the player's phone, ticked live if the game is on."""
    b = get_object_or_404(TicketBook.objects.select_related("game"), token=token)
    if not (b.first <= n <= b.last):
        raise Http404
    run = b.runs.filter(active=True).first()
    called = run.state.get("called", []) if run else []
    ctx = _ticket_ctx(b, n, called) if b.game.kind != Game.RAFFLE else {"serial": b.serial(n), "n": n}
    res = G.check(b.game.kind, G.ticket(b, n), called) if run and b.game.kind != Game.RAFFLE else None
    return render(request, "vibe/ticket_public.html", {"b": b, "t": ctx, "run": run, "res": res,
                                                       "in_play": run.in_play(n) if run else False})


# --- running a game ------------------------------------------------------------------------------------

@login_required
@require_POST
def run_start(request):
    game = get_object_or_404(_games(request.user), pk=request.POST.get("game"))
    site = get_object_or_404(_sites(request.user), pk=request.POST.get("site"))
    book = None
    if request.POST.get("book"):
        book = get_object_or_404(_books(request.user).filter(game=game), pk=request.POST["book"])
    lo = hi = None
    if book:
        try:
            lo = book.number(request.POST.get("serial_from") or book.first) or book.first
            hi = book.number(request.POST.get("serial_to") or book.last) or book.last
        except ValueError:
            lo, hi = book.first, book.last
        if hi < lo:
            lo, hi = hi, lo
    with transaction.atomic():
        GameRun.objects.filter(site=site, active=True).update(active=False, ended_at=timezone.now())
        state = {"pattern": "line", "called": [], "log": []}
        if game.kind == Game.HIGHERLOWER:
            deck = G.new_deck()
            state.update(deck=deck[1:], cards=[deck[0]])
        if game.kind == Game.QUIZ:
            state.update(r=0, q=-1, phase="intro")
        if game.kind == Game.CARDSRIGHT:
            mode = request.POST.get("mode") or game.config.get("mode") or "show"
            cards = {"gamble": G.pycr_new_gamble, "knockout": G.pycr_new_knockout}.get(mode)
            state["cards_state"] = cards(game.config) if cards else G.pycr_new_show(
                game.config, (game.config.get("team_a") or "Team A", game.config.get("team_b") or "Team B"))
        run = GameRun.objects.create(game=game, site=site, book=book, serial_from=lo, serial_to=hi, state=state,
                                     on_screen=request.POST.get("on_screen", "on") == "on")
    if game.kind == Game.MUSICBINGO and game.config.get("playlist"):
        for p in site.players.all():
            Command.objects.create(player=p, kind="override", created_by=request.user,
                                   args={"playlist": game.config["playlist"], "hours": 4, "shuffle": True})
    flash.success(request, f"{game.name} is live at {site.name}" + (" — on the screens now." if run.on_screen else "."))
    return redirect("vibe:run", run.pk)


def _save(run, **changes):
    run.state.update(changes)
    run.rev += 1
    run.save(update_fields=["state", "rev", "active", "on_screen", "ended_at", "serial_from", "serial_to"])


@login_required
def run_control(request, pk):
    run = get_object_or_404(_runs(request.user), pk=pk)
    a = access_for(request.user)
    if request.method == "POST":
        if not a.can("control"):
            raise PermissionDenied
        msg = _act(request, run)
        if request.headers.get("x-requested-with") == "fetch":
            return JsonResponse({"ok": True, "msg": msg, "state": _public_state(run, request, host=True)})
        if msg:
            flash.info(request, msg)
        return redirect("vibe:run", run.pk)
    screen = request.build_absolute_uri(reverse("vibe_api:game_screen", args=[run.token]))
    return render(request, "vibe/game_run.html", {
        "run": run, "game": run.game, "screen_url": screen, "patterns": G.PATTERNS.get(run.game.kind, []),
        "state_json": json.dumps(_public_state(run, request, host=True)).replace("</", "<\\/")})


def _act(request, run):
    P, k, s = request.POST, run.game.kind, run.state
    act = P.get("action", "")
    if act == "end":
        run.active, run.ended_at = False, timezone.now()
        _save(run)
        if k == Game.MUSICBINGO:
            for p in run.site.players.all():
                Command.objects.create(player=p, kind="clear_override", created_by=request.user)
        return "Game ended."
    if act == "screen":
        run.on_screen = not run.on_screen
        _save(run)
        return "Showing on the screens." if run.on_screen else "Taken off the screens."
    if act == "range" and run.book:
        lo, hi = run.book.number(P.get("serial_from", "")), run.book.number(P.get("serial_to", ""))
        if lo and hi:
            run.serial_from, run.serial_to = min(lo, hi), max(lo, hi)
            _save(run)
            return f"In play: {run.book.serial(run.serial_from)} – {run.book.serial(run.serial_to)}"
        return "Those serials aren't in this book."
    if act == "pattern":
        _save(run, pattern=P.get("pattern", "line"), display=None)
        return ""
    if act == "call" and k in (Game.BINGO90, Game.BINGO75):
        n = G.next_number(k, s.get("called", []))
        if n is None:
            return "Every number has been called."
        _save(run, called=s.get("called", []) + [n], last=n, call=G.call_name(k, n), display=None)
        return ""
    if act == "callnum" and k in (Game.BINGO90, Game.BINGO75):       # a number called from a real ball machine
        try:
            n = int(P.get("n"))
        except (TypeError, ValueError):
            return ""
        if n in s.get("called", []) or not 1 <= n <= (75 if k == Game.BINGO75 else 90):
            return ""
        _save(run, called=s.get("called", []) + [n], last=n, call=G.call_name(k, n), display=None)
        return ""
    if act == "undo" and s.get("called"):
        c = s["called"][:-1]
        _save(run, called=c, last=c[-1] if c else None, call=G.call_name(k, c[-1]) if c else "", display=None)
        return "Last call taken back."
    if act == "check" and run.book:
        n = run.book.number(P.get("serial", ""))
        if n is None:
            return f"{P.get('serial')} isn't a ticket in {run.book.name}."
        res = G.check(k, G.ticket(run.book, n), s.get("called", []))
        ok = run.in_play(n)
        win = ok and G.wins(k, s.get("pattern", "line"), res)
        chk = {"serial": run.book.serial(n), "n": n, "in_play": ok, "win": win, **res}
        if P.get("show") == "1":
            _save(run, check=chk, display={"type": "ticket", "n": n, "win": win})
        else:
            _save(run, check=chk)
        return ""
    if act == "show_ticket" and run.book:
        n = int(P.get("n"))
        res = G.check(k, G.ticket(run.book, n), s.get("called", []))
        win = run.in_play(n) and G.wins(k, s.get("pattern", "line"), res)
        winners = s.get("winners", [])
        if win and P.get("confirm") == "1":
            winners = winners + [{"serial": run.book.serial(n), "pattern": s.get("pattern"), "at": timezone.now().isoformat()}]
        _save(run, display={"type": "ticket", "n": n, "win": win}, winners=winners)
        return ""
    if act == "hide":
        _save(run, display=None)
        return ""
    if act == "spin" and k == Game.WHEEL:
        i, spin_id = G.spin(run.game.config.get("segments"))
        segs = run.game.config.get("segments") or G.DEFAULT_WHEEL
        _save(run, spin={"i": i, "id": spin_id, "at": timezone.now().timestamp()},
              log=(s.get("log", []) + [segs[i]["label"]])[-30:])
        return ""
    if act == "draw" and k == Game.RAFFLE:
        lo = run.serial_from or (run.book.first if run.book else 1)
        hi = run.serial_to or (run.book.last if run.book else int(P.get("hi") or 100))
        n = G.draw(lo, hi, s.get("drawn", []))
        if n is None:
            return "Every ticket in range has been drawn."
        label = run.book.serial(n) if run.book else str(n)
        _save(run, drawn=s.get("drawn", []) + [n], last_draw={"n": n, "label": label, "id": timezone.now().timestamp()},
              log=(s.get("log", []) + [label])[-30:])
        return ""
    if k == Game.QUIZ:
        from .quizviews import host_action
        return host_action(request, run, act, lambda **kw: _save(run, **kw))
    if k == Game.CARDSRIGHT and act.startswith(("c_", "g_", "k_")):
        cs = dict(s.get("cards_state") or {})
        if act == "c_mode":
            m = P.get("mode")
            cs = {"gamble": G.pycr_new_gamble, "knockout": G.pycr_new_knockout}.get(m, lambda c: G.pycr_new_show(c))(run.game.config)
            _save(run, cards_state=cs)
            return ""
        msg = G.pycr_act(cs, act, P, run.game.config)
        _save(run, cards_state=cs)
        return msg
    if k == Game.HIGHERLOWER and act in ("card", "reshuffle"):
        if act == "reshuffle" or not s.get("deck"):
            d = G.new_deck()
            _save(run, deck=d[1:], cards=[d[0]], guess=None)
        else:
            _save(run, deck=s["deck"][1:], cards=(s.get("cards", []) + [s["deck"][0]])[-12:], guess=P.get("guess"))
        return ""
    return ""


# --- what the screen (and the control page) sees ------------------------------------------------------------

def _public_state(run, request=None, host=False):
    g, s, k = run.game, run.state, run.game.kind
    out = {"kind": k, "name": g.name, "prize": g.config.get("prize", ""), "theme": g.config.get("theme", "neon"),
           "venue": run.site.name, "active": run.active, "rev": run.rev, "pattern": s.get("pattern"),
           "pattern_label": dict(G.PATTERNS.get(k, [])).get(s.get("pattern"), "")}
    if k in (Game.BINGO90, Game.BINGO75):
        out.update(called=s.get("called", []), last=s.get("last"), call=s.get("call", ""), top=75 if k == Game.BINGO75 else 90)
    if k == Game.MUSICBINGO:
        ids = s.get("called", [])
        tr = {t.pk: t for t in Track.objects.filter(pk__in=ids)}
        out["songs"] = [{"title": tr[i].title, "artist": tr[i].artist} for i in ids if i in tr]
        out["now"] = s.get("now")
    if run.book:
        out["range"] = [run.book.serial(run.serial_from or run.book.first), run.book.serial(run.serial_to or run.book.last)]
    d = s.get("display")
    if d and d.get("type") == "ticket" and run.book:
        t = _ticket_ctx(run.book, d["n"], s.get("called", []))
        out["display"] = {"type": "ticket", "win": d.get("win"), "ticket": t}
    out["check"] = s.get("check")
    out["winners"] = s.get("winners", [])
    if k == Game.WHEEL:
        out.update(segments=g.config.get("segments") or G.DEFAULT_WHEEL, spin=s.get("spin"), log=s.get("log", []))
    if k == Game.RAFFLE:
        out.update(last_draw=s.get("last_draw"), log=s.get("log", []))
    if k == Game.QUIZ:
        from .quizviews import public_state
        out.update(public_state(run, request=request, host=host))
    if k == Game.CARDSRIGHT:
        cs = s.get("cards_state") or {}
        if cs.get("pending") and timezone.now().timestamp() >= cs["pending"]["at"]:   # knockout countdown finished
            G.pycr_act(cs, "k_reveal", {}, g.config)
            run.state["cards_state"] = cs
            run.rev += 1
            run.save(update_fields=["state", "rev"])
        out["pycr"] = G.pycr_public(cs)
        out["star"] = g.config.get("star_prize", "")
    if k == Game.HIGHERLOWER:
        out.update(cards=s.get("cards", []), left=len(s.get("deck", [])), guess=s.get("guess"))
    return out


@xframe_options_exempt          # the venue box shows it in an iframe over its signage
def game_screen(request, token):
    run = get_object_or_404(GameRun.objects.select_related("game", "site"), token=token)
    return render(request, "vibe/game_screen.html", {"run": run, "token": token})


def game_state(request, token):
    run = get_object_or_404(GameRun.objects.select_related("game", "site", "book"), token=token)
    if not run.active:
        return JsonResponse({"active": False})
    resp = JsonResponse(_public_state(run, request))
    resp["Cache-Control"] = "no-store"
    return resp


@login_required
def run_state(request, pk):
    run = get_object_or_404(_runs(request.user), pk=pk)
    return JsonResponse(_public_state(run, request, host=True))


@login_required
def run_winners(request, pk):
    run = get_object_or_404(_runs(request.user), pk=pk)
    return JsonResponse({"pattern": run.state.get("pattern"), "winners": G.winners(run)})


def heartbeat_game(player, status, base):
    """Called on each player heartbeat: music bingo ticks off the song playing; returns the screen URL
    of the venue's live game (if it's on the screens)."""
    run = (GameRun.objects.filter(site_id=player.site_id, active=True).select_related("game", "book")
           .order_by("-started_at").first())
    if run is None:
        return None
    if run.game.kind == Game.MUSICBINGO:
        np = (status or {}).get("now_playing") or {}
        tid = np.get("id") if np.get("kind") == "track" else None
        pool = set(run.book.pool) if run.book else set()
        if tid and (not pool or tid in pool) and tid not in run.state.get("called", []):
            run.state["called"] = run.state.get("called", []) + [tid]
            run.state["now"] = {"title": np.get("title"), "artist": np.get("artist")}
            run.rev += 1
            run.save(update_fields=["state", "rev"])
    if not run.on_screen:
        return {"url": None}
    return {"url": base + reverse("vibe_api:game_screen", args=[run.token]), "kind": run.game.kind}
