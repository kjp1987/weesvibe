"""WEESvibe quiz: the builder, question packs (WEES starter pack, Open Trivia DB, music rounds from the
library), the host's controls, the teams' phone page (QR, no app) and what the TV shows."""
import base64
import json
import os
import random
import time
import urllib.parse
import urllib.request

from django.contrib import messages as flash
from django.contrib.auth.decorators import login_required
from django.db import IntegrityError, transaction
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from . import core
from . import quizcore as Q
from .models import Command, Game, GameRun, QuizAnswer, QuizTeam, Track

PACK_FILE = os.path.join(os.path.dirname(__file__), "quiz_pack.json")
OTDB = "https://opentdb.com"
OTDB_CATEGORIES = {9: "General Knowledge", 10: "Books", 11: "Film", 12: "Music", 13: "Musicals & Theatre", 14: "Television",
                   15: "Video Games", 16: "Board Games", 17: "Science & Nature", 18: "Computers", 19: "Mathematics",
                   20: "Mythology", 21: "Sport", 22: "Geography", 23: "History", 24: "Politics", 25: "Art",
                   26: "Celebrities", 27: "Animals", 28: "Vehicles", 29: "Comics", 30: "Gadgets",
                   31: "Anime & Manga", 32: "Cartoons & Animations"}
MAX_TEAMS = 60


def rounds_of(game):
    return Q.normalise_quiz(game.config or {})


# --- builder ----------------------------------------------------------------------------------------------

@login_required
def quiz_builder(request, pk):
    from .games import _games
    game = get_object_or_404(_games(request.user), pk=pk, kind=Game.QUIZ)
    if request.method == "POST":
        try:
            rounds = json.loads(request.POST.get("rounds") or "[]")
            assert isinstance(rounds, list)
        except (ValueError, AssertionError):
            flash.error(request, "Couldn't read the quiz — nothing saved.")
            return redirect("vibe:quiz_builder", game.pk)
        cfg = dict(game.config or {})
        cfg["rounds"] = Q.normalise_quiz({"rounds": rounds})
        cfg.pop("questions", None)
        cfg["jokers"] = request.POST.get("jokers") == "on"
        cfg["sources"] = sorted({q.get("source") for r in cfg["rounds"] for q in r["questions"] if q.get("source")})
        game.config = cfg
        game.save(update_fields=["config"])
        n = sum(len(r["questions"]) for r in cfg["rounds"])
        flash.success(request, f"Saved {game.name}: {len(cfg['rounds'])} rounds, {n} questions.")
        return redirect("vibe:quiz_builder", game.pk)
    try:
        genres = core.library_genres("audio")[:40]
    except Exception:  # noqa: BLE001
        genres = []
    return render(request, "vibe/quiz_builder.html", {
        "game": game, "rounds_json": json.dumps(rounds_of(game)).replace("</", "<\\/"),
        "types_json": json.dumps({k: {"label": v[0], "input": v[1], "help": v[2]} for k, v in Q.TYPES.items()}),
        "packs": [p["name"] for p in _pack()], "otdb": OTDB_CATEGORIES, "genres": genres,
        "media": json.dumps(_quiz_images(request.user)).replace("</", "<\\/")})


def _quiz_images(user):
    from .access import vscope
    from .models import MediaItem
    return list(vscope(user, MediaItem.objects.filter(kind="image"), "group").values("pk", "name")[:300])


def _pack():
    try:
        with open(PACK_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return []


@login_required
def quiz_pack(request):
    """A ready-made round for the builder (JSON): ?source=starter|opentdb|music_intro|guess_year|who_sang."""
    g = request.GET
    src = g.get("source")
    n = max(3, min(20, int(g.get("count") or 10)))
    try:
        if src == "starter":
            p = next((p for p in _pack() if p["name"] == g.get("name")), None)
            if not p:
                raise Http404
            return JsonResponse({"round": p})
        if src == "opentdb":
            return JsonResponse({"round": _from_opentdb(g.get("category"), n, g.get("difficulty"), g.get("type"))})
        if src in ("music_intro", "guess_year", "who_sang"):
            return JsonResponse({"round": _music_round(src, n, g.getlist("genre"), g.get("year_from"), g.get("year_to"))})
    except (urllib.error.URLError, OSError, ValueError) as e:
        return JsonResponse({"error": f"Couldn't get questions: {e}"}, status=502)
    return JsonResponse({"error": "Unknown source"}, status=400)


_last_otdb = [0.0]


def _from_opentdb(category, n, difficulty, qtype):
    """Open Trivia DB (CC BY-SA 4.0 — credited on the TV when used). 1 request per 5 s per IP."""
    wait = _last_otdb[0] + 5.2 - time.time()
    if wait > 0:
        time.sleep(wait)
    params = {"amount": n, "encode": "base64"}
    if category and str(category).isdigit():
        params["category"] = category
    if difficulty in ("easy", "medium", "hard"):
        params["difficulty"] = difficulty
    if qtype in ("multiple", "boolean"):
        params["type"] = qtype
    req = urllib.request.Request(f"{OTDB}/api.php?" + urllib.parse.urlencode(params), headers={"User-Agent": "WEESvibe-quiz/1.0"})
    with urllib.request.urlopen(req, timeout=15) as r:
        d = json.loads(r.read())
    _last_otdb[0] = time.time()
    if d.get("response_code") != 0:
        raise ValueError({1: "not enough questions for that choice", 5: "rate limited — try again in a few seconds"}
                         .get(d.get("response_code"), f"code {d.get('response_code')}"))
    dec = lambda s: base64.b64decode(s).decode("utf-8", "replace")  # noqa: E731
    qs = []
    for x in d["results"]:
        right = dec(x["correct_answer"])
        if dec(x["type"]) == "boolean":
            qs.append({"type": "true_false", "q": dec(x["question"]), "options": ["True", "False"],
                       "answer": 0 if right == "True" else 1, "source": "opentdb"})
        else:
            opts = [right] + [dec(w) for w in x["incorrect_answers"]]
            random.shuffle(opts)
            qs.append({"type": "multiple_choice", "q": dec(x["question"]), "options": opts, "answer": opts.index(right),
                       "source": "opentdb"})
    name = OTDB_CATEGORIES.get(int(category), "General knowledge") if str(category or "").isdigit() else "General knowledge"
    return {"name": name, "questions": qs}


def _music_round(kind, n, genres, year_from, year_to):
    """Music rounds from the WEES library (played through the venue's speakers)."""
    rows = core.library_search(genres=[x for x in genres if x], year_from=year_from or None, year_to=year_to or None,
                               clean_only=True, limit=max(n * 4, 40), kind="audio", order="random")
    rows = [r for r in rows if r.get("title") and r.get("artist") and (kind != "guess_year" or r.get("year"))]
    picks = rows[:n]
    qs = []
    for r in picks:
        t = core.track_for(r)
        clip = {"track": t.pk, "start": 0 if kind == "music_intro" else 45, "secs": 8 if kind == "music_intro" else 15}
        if kind == "music_intro":
            qs.append({"type": "music_intro", "q": "Name the song and the artist", "answer": r["title"],
                       "accept": [f"{r['artist']} {r['title']}", f"{r['title']} {r['artist']}"], "clip": clip,
                       "reveal_extra": f"{r['title']} — {r['artist']}"})
        elif kind == "guess_year":
            qs.append({"type": "guess_year", "q": "What year was this released?", "answer": int(r["year"]), "tolerance": 1,
                       "clip": clip, "reveal_extra": f"{r['title']} — {r['artist']} ({r['year']})"})
        else:   # who sang it: multiple choice of artists
            others = list({x["artist"] for x in rows if x["artist"] != r["artist"]})
            random.shuffle(others)
            opts = [r["artist"]] + others[:3]
            random.shuffle(opts)
            qs.append({"type": "multiple_choice", "q": "Who sings this?", "options": opts, "answer": opts.index(r["artist"]),
                       "clip": clip, "reveal_extra": r["title"]})
    label = {"music_intro": "Name that intro", "guess_year": "Guess the year", "who_sang": "Who sang it?"}[kind]
    return {"name": label, "questions": qs}


# --- running a quiz: host actions (called from games._act) ---------------------------------------------------

def _cur(run):
    rounds = rounds_of(run.game)
    r, q = run.state.get("r", 0), run.state.get("q", -1)
    if 0 <= r < len(rounds) and 0 <= q < len(rounds[r]["questions"]):
        return rounds, rounds[r], rounds[r]["questions"][q]
    return rounds, (rounds[r] if 0 <= r < len(rounds) else None), None


def host_action(request, run, act, save):
    P, s = request.POST, run.state
    rounds = rounds_of(run.game)
    if act == "q_open":                                  # open question r/q (or the next one)
        r, q = int(P.get("r", s.get("r", 0))), int(P.get("q", s.get("q", -1) + 1))
        if r >= len(rounds):
            return "That's the end of the quiz."
        if q >= len(rounds[r]["questions"]):
            r, q = r + 1, 0
            if r >= len(rounds):
                save(phase="end")
                return "That was the last question."
        qd = rounds[r]["questions"][q]
        clips = list(s.get("clips") or [])
        if qd.get("clip"):
            clips.append(qd["clip"]["track"])
        save(r=r, q=q, phase="question", started=time.time(), clue=1, buzz=[], locked=[], clips=clips[-50:])
        if qd.get("clip") and P.get("autoplay", "1") == "1":
            _play_clip(request, run, qd["clip"])
        return ""
    if act == "q_round":
        r = int(P.get("r", s.get("r", 0) + (1 if s.get("phase") not in (None, "intro") else 0)))
        save(r=max(0, min(r, len(rounds) - 1)), q=-1, phase="round")
        return ""
    if act == "q_close":
        save(phase="closed")
        return ""
    if act == "q_reveal":
        _rounds, rnd, qd = _cur(run)
        if qd and qd["type"] in Q.NEAREST:
            ans = list(run.answers.filter(r=s["r"], q=s["q"]))
            Q.settle_nearest(qd, ans)
            for a in ans:
                a.save(update_fields=["correct", "points"])
        save(phase="reveal")
        return ""
    if act == "q_clue":
        save(clue=s.get("clue", 1) + 1)
        return ""
    if act == "q_board":
        save(phase="board")
        return ""
    if act == "q_intro":
        save(phase="intro")
        return ""
    if act == "q_end":
        save(phase="end")
        return ""
    if act == "clip":
        _r, _rnd, qd = _cur(run)
        if qd and qd.get("clip"):
            c = dict(qd["clip"])
            c["secs"] = int(P.get("secs") or c.get("secs") or 8)
            _play_clip(request, run, c)
            if qd["type"] == "name_that_tune":
                save(plays=s.get("plays", 0) + 1)
            return f"Playing {c['secs']} seconds at {run.site.name}."
        return "This question has no clip."
    if act == "mark":
        a = get_object_or_404(QuizAnswer, pk=P.get("answer"), run=run)
        _r, rnd, qd = _cur(run)
        ok = P.get("ok") == "1"
        base = (qd or {}).get("points", 1)
        if qd and qd["type"] in ("name_that_tune",):
            base = max(1, 3 - max(0, s.get("plays", 1) - 1))     # fewer plays, more points
        a.correct, a.marked_by_host = ok, True
        a.points = base if ok else (-base if rnd and rnd.get("evil") else 0)
        a.save(update_fields=["correct", "points", "marked_by_host"])
        if qd and Q.INPUT[qd["type"]] == "buzz" and not ok:     # wrong buzz: locked out, next team can go
            save(locked=list(set(s.get("locked", [])) | {a.team_id}))
        return ""
    if act == "award":
        t = get_object_or_404(QuizTeam, pk=P.get("team"), run=run)
        try:
            t.bonus += int(P.get("points") or 0)
        except ValueError:
            return ""
        t.save(update_fields=["bonus"])
        save()
        return ""
    if act == "kick":
        QuizTeam.objects.filter(pk=P.get("team"), run=run).update(kicked=True)
        save()
        return ""
    return ""


def _play_clip(request, run, clip):
    t = Track.objects.filter(pk=clip.get("track")).first()
    if not t:
        return
    base = f"{request.scheme}://{request.get_host()}"
    for p in run.site.players.all():
        Command.objects.create(player=p, kind="clip", created_by=request.user if request.user.is_authenticated else None,
                               args={"url": f"{base}/api/vibe/media/track/{t.pk}", "track": t.pk, "ext": t.ext or ".mp3",
                                     "start": int(clip.get("start") or 0), "secs": int(clip.get("secs") or 8)})


# --- what the TV / host / phones see ---------------------------------------------------------------------------

def leaderboard(run, rounds=None):
    rounds = rounds or rounds_of(run.game)
    answers = list(run.answers.all())
    by_team = {}
    for a in answers:
        by_team.setdefault(a.team_id, []).append(a)
    rows = [{"id": t.pk, "name": t.name, "score": Q.total(t, rounds, by_team.get(t.pk, [])),
             "joker": t.joker_round}
            for t in run.teams.filter(kicked=False)]
    rows.sort(key=lambda x: (-x["score"], x["name"].lower()))
    return rows


def public_state(run, request=None, host=False, team=None):
    rounds = rounds_of(run.game)
    s = run.state
    phase = s.get("phase", "intro")
    r, qi = s.get("r", 0), s.get("q", -1)
    rnd = rounds[r] if 0 <= r < len(rounds) else None
    qd = rnd["questions"][qi] if rnd and 0 <= qi < len(rnd["questions"]) else None
    reveal = phase == "reveal"
    out = {"phase": phase, "round": r + 1, "rounds": len(rounds), "round_name": rnd["name"] if rnd else "",
           "round_flags": {k: rnd.get(k) for k in ("speed", "evil", "joker")} if rnd else {},
           "qn": qi + 1, "qcount": len(rnd["questions"]) if rnd else 0, "started": s.get("started"),
           "teams": run.teams.filter(kicked=False).count(), "jokers": bool(run.game.config.get("jokers", True)),
           "round_names": [x["name"] for x in rounds],
           "credit": "Some questions from the Open Trivia Database (opentdb.com), CC BY-SA 4.0"
           if "opentdb" in (run.game.config.get("sources") or []) else ""}
    if request is not None:
        from .games import public_url
        join = public_url(request, reverse("vibe_api:quiz_phone", args=[run.token]))
        out["join"] = join
        if phase in ("intro", "round", "board") or host:
            from .games import _qr_svg
            out["join_qr"] = _qr_svg(join)
    if qd and phase in ("question", "closed", "reveal"):
        pq = Q.question_for_phone(qd, reveal=reveal)
        if qd["type"] in Q.PROGRESSIVE:
            pq["clues"] = (qd.get("clues") or [])[:max(1, s.get("clue", 1))]
            pq["clue_total"] = len(qd.get("clues") or [])
        if pq.get("image"):
            pq["image_url"] = reverse("vibe_api:quiz_image", args=[run.token, pq["image"]])
        if reveal:
            pq["reveal_extra"] = qd.get("reveal_extra", "")
        out["question"] = pq
        ans = list(run.answers.filter(r=r, q=qi).select_related("team"))
        out["answered"] = len(ans)
        if reveal and Q.INPUT[qd["type"]] == "choice":
            counts = [0] * len(qd.get("options") or [])
            for a in ans:
                try:
                    counts[int(a.value)] += 1
                except (TypeError, ValueError, IndexError):
                    pass
            out["counts"] = counts
        if reveal:
            out["right_teams"] = [a.team.name for a in ans if a.correct][:20]
            if qd["type"] in Q.NEAREST or qd["type"] == "guess_year":
                out["closest"] = [{"team": a.team.name, "value": a.value} for a in sorted(
                    ans, key=lambda a: abs(float(a.value or 0) - float(qd.get("answer") or 0)))[:5]]
        if Q.INPUT[qd["type"]] == "buzz":
            out["buzz"] = [a.team.name for a in ans if a.team_id not in (s.get("locked") or [])][:6]
        if host:
            out["answers"] = [{"id": a.pk, "team": a.team.name, "team_id": a.team_id, "value": a.value,
                               "secs": round(a.ms / 1000, 1), "correct": a.correct, "points": a.points,
                               "host": a.marked_by_host} for a in ans]
            out["host_answer"] = Q.question_for_phone(qd, reveal=True).get("answer")
            out["host_q"] = qd
    if phase in ("board", "end", "round", "reveal") or host:
        out["board"] = leaderboard(run, rounds)[:30 if host else 12]
    if host:
        out["plan"] = [{"name": x["name"], "questions": [{"label": Q.TYPES[q["type"]][0], "q": (q.get("q") or "")[:80],
                                                          "clip": bool(q.get("clip"))} for q in x["questions"]]} for x in rounds]
    if team is not None:
        mine = run.answers.filter(team=team, r=r, q=qi).first() if qd else None
        out["me"] = {"name": team.name, "joker": team.joker_round, "kicked": team.kicked,
                     "answered": mine is not None, "value": mine.value if mine else None,
                     "correct": mine.correct if (mine and reveal) else None, "points": mine.points if (mine and reveal) else None,
                     "score": next((x["score"] for x in leaderboard(run, rounds) if x["id"] == team.pk), 0),
                     "locked": team.pk in (s.get("locked") or [])}
    return out


# --- the teams' phones ---------------------------------------------------------------------------------------------

def _team(request, run):
    tok = request.COOKIES.get(f"vq{run.pk}") or request.headers.get("X-Team")
    return QuizTeam.objects.filter(run=run, token=tok).first() if tok else None


def quiz_phone(request, token):
    run = get_object_or_404(GameRun.objects.select_related("game", "site"), token=token, game__kind=Game.QUIZ)
    team = _team(request, run)
    if request.method == "POST" and not team:
        name = " ".join((request.POST.get("name") or "").split())[:40]
        if not name:
            return render(request, "vibe/quiz_phone.html", {"run": run, "error": "Give your team a name."})
        if run.teams.count() >= MAX_TEAMS:
            return render(request, "vibe/quiz_phone.html", {"run": run, "error": "This quiz is full."})
        try:
            with transaction.atomic():
                team = QuizTeam.objects.create(run=run, name=name)
        except IntegrityError:
            return render(request, "vibe/quiz_phone.html", {"run": run, "error": "That team name is taken — pick another."})
        run.rev += 1
        run.save(update_fields=["rev"])
        resp = redirect("vibe_api:quiz_phone", run.token)
        resp.set_cookie(f"vq{run.pk}", team.token, max_age=60 * 60 * 12, samesite="Lax", secure=request.is_secure())
        return resp
    return render(request, "vibe/quiz_phone.html", {"run": run, "team": team})


def quiz_phone_state(request, token):
    run = get_object_or_404(GameRun.objects.select_related("game", "site"), token=token, game__kind=Game.QUIZ)
    if not run.active:
        return JsonResponse({"phase": "over"})
    team = _team(request, run)
    st = public_state(run, team=team) if team else {"phase": "join"}
    st.pop("board", None) if team and st.get("phase") not in ("board", "end", "reveal") else None
    resp = JsonResponse(st)
    resp["Cache-Control"] = "no-store"
    return resp


@csrf_exempt                     # team token cookie/header is the credential; JSON only
@require_POST
def quiz_phone_answer(request, token):
    run = get_object_or_404(GameRun.objects.select_related("game"), token=token, game__kind=Game.QUIZ, active=True)
    team = _team(request, run)
    if not team or team.kicked:
        return JsonResponse({"error": "Join the quiz first."}, status=403)
    try:
        body = json.loads(request.body or b"{}")
    except ValueError:
        return JsonResponse({"error": "bad request"}, status=400)
    s = run.state
    if body.get("joker") is not None:                       # play the joker on a round that hasn't started
        r = int(body["joker"])
        rounds = rounds_of(run.game)
        if team.joker_round is None and 0 <= r < len(rounds) and rounds[r].get("joker", True) and run.game.config.get("jokers", True) \
                and (r > s.get("r", 0) or (r == s.get("r", 0) and s.get("phase") in ("intro", "round"))):
            team.joker_round = r
            team.save(update_fields=["joker_round"])
            run.rev += 1
            run.save(update_fields=["rev"])
            return JsonResponse({"ok": True})
        return JsonResponse({"error": "Jokers must be played before the round starts."}, status=400)
    if s.get("phase") != "question":
        return JsonResponse({"error": "Answers are closed."}, status=400)
    rounds, rnd, qd = _cur(run)
    if not qd:
        return JsonResponse({"error": "No question open."}, status=400)
    ms = int(max(0, time.time() - float(s.get("started") or time.time())) * 1000)
    if ms > (qd["seconds"] + 2) * 1000 and Q.INPUT[qd["type"]] != "buzz":
        return JsonResponse({"error": "Time's up!"}, status=400)
    if Q.INPUT[qd["type"]] == "buzz" and team.pk in (s.get("locked") or []):
        return JsonResponse({"error": "You're locked out of this one."}, status=400)
    value = body.get("value")
    if isinstance(value, str):
        value = value.strip()[:200]
    elif isinstance(value, list):
        value = [str(v).strip()[:120] for v in value][:12]
    ok, pts = Q.mark(qd, value, ms, s.get("clue", 1), rnd)
    try:
        with transaction.atomic():
            QuizAnswer.objects.create(run=run, team=team, r=s["r"], q=s["q"], value=value, ms=ms,
                                      clues_seen=s.get("clue", 1), correct=ok, points=pts)
    except IntegrityError:
        return JsonResponse({"error": "You've already answered."}, status=400)
    run.rev += 1
    run.save(update_fields=["rev"])
    return JsonResponse({"ok": True})


def quiz_image(request, token, pk):
    from django.http import FileResponse
    from .models import MediaItem
    run = get_object_or_404(GameRun.objects.select_related("site"), token=token)
    from django.db.models import Q as DQ
    m = get_object_or_404(MediaItem.objects.filter(DQ(group_id=run.site.group_id) | DQ(group__isnull=True)), pk=pk)
    return FileResponse(m.file.open("rb"))
