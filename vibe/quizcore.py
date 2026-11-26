"""WEESvibe pub quiz engine — every common UK pub-quiz / game-show round type.

A quiz (Game kind "quiz") is config["rounds"] = [{name, speed, evil, joker, questions: [question]}].
A question = {type, q, options, answer, accept, tolerance, clues, items, image, clip, points, seconds}:
  choice  types: answer = index of the right option
  text    types: answer = the right text, accept = other answers that also count (fuzzy-matched)
  number  types: answer = the number; tolerance = how close still scores (nearest wins scores the closest)
  order   types: items in the RIGHT order (phones get them shuffled)
  list    types: answer = list of right answers, one point each
  buzz    types: fastest team buzzes; the host marks it
Scoring: points (default 1) · speed rounds pay up to 10 sliding down to 5 over the timer (Kahoot-style) ·
progressive clue rounds pay more the fewer clues were seen · joker doubles a team's chosen round ·
evil rounds take a point off for a wrong answer."""
import difflib
import random
import re

TYPES = {
    # key: (label, input, help)
    "multiple_choice": ("Multiple choice", "choice", "Question with 2–6 answers; one is right."),
    "true_false": ("True or false", "choice", "A statement — true or false."),
    "odd_one_out": ("Odd one out", "choice", "Four things; which doesn't belong?"),
    "picture_choice": ("Picture — multiple choice", "choice", "Show a picture, pick the answer."),
    "picture": ("Picture round", "text", "Show a picture (face, logo, flag, place, baby photo) — type who/what."),
    "general": ("Open answer", "text", "Classic pub-quiz question — teams type the answer."),
    "music_intro": ("Name that intro", "text", "Plays the first seconds of a song in the venue — name it (and the artist)."),
    "name_that_tune": ("Name that tune (buzzer)", "buzz", "Clip plays; first team to buzz answers. Play it longer if nobody gets it."),
    "cover_version": ("Cover versions / TV themes", "text", "Play a clip; name the original artist / the show."),
    "finish_lyric": ("Finish the lyric", "text", "Show a line with the end missing."),
    "guess_year": ("Guess the year", "number", "Song or event — what year? Closest scores."),
    "nearest": ("Nearest wins", "number", "A number question — closest team wins the points."),
    "ordering": ("Put in order", "order", "Put 3–6 things in order (oldest first, smallest first…)."),
    "fill_blank": ("Fill the blank", "text", "A phrase with a missing word."),
    "anagram": ("Anagram", "text", "Unscramble the letters."),
    "emoji": ("Emoji / rebus", "text", "Decode the emoji — film, song, phrase."),
    "first_letter": ("First letter", "text", "The answer begins with the letter shown."),
    "who_am_i": ("Who am I?", "text", "Clues get easier — answer early for more points."),
    "connections": ("Connections", "text", "Clues appear one by one — what links them? Fewer clues, more points."),
    "top_list": ("Top list", "list", "Name as many as you can from a list — a point each."),
    "fastest_finger": ("Fingers on buzzers", "buzz", "First team to buzz gets to answer."),
    "jackpot": ("Jackpot question", "text", "One hard question for the prize — all or nothing."),
    "tie_breaker": ("Tie-breaker", "number", "Closest number wins; then fastest."),
}
INPUT = {k: v[1] for k, v in TYPES.items()}
PROGRESSIVE = {"who_am_i", "connections"}
CLIP_TYPES = {"music_intro", "name_that_tune", "cover_version", "guess_year"}
NEAREST = {"nearest", "tie_breaker"}

_ARTICLES = re.compile(r"^(the|a|an)\s+")


def norm(s):
    s = str(s or "").lower().replace("&", "and")
    s = re.sub(r"[\(\[].*?[\)\]]", " ", s)
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return _ARTICLES.sub("", s)


def text_match(given, right, accept=()):
    """True = right, False = clearly wrong, None = close — let the host decide."""
    g = norm(given)
    if not g:
        return False
    best = 0.0
    for want in [right, *(accept or [])]:
        w = norm(want)
        if not w:
            continue
        if g == w or (len(g) > 3 and " " in w and g == w.split(" ")[-1]):     # "Lennon" for "John Lennon"
            return True
        if len(g) >= 4 and w.replace(" ", "") == g.replace(" ", ""):
            return True
        best = max(best, difflib.SequenceMatcher(None, g, w).ratio())
    if best >= 0.88:
        return True
    if best >= 0.7:
        return None
    return False


def normalise_quiz(cfg):
    """Old single-list quizzes → one round; fill in defaults."""
    rounds = cfg.get("rounds")
    if not rounds and cfg.get("questions"):
        rounds = [{"name": "Round 1", "questions": [{**q, "type": q.get("type", "multiple_choice")} for q in cfg["questions"]]}]
    out = []
    for i, r in enumerate(rounds or []):
        qs = []
        for q in r.get("questions") or []:
            t = q.get("type") if q.get("type") in TYPES else "multiple_choice"
            if t == "true_false" and not q.get("options"):
                q = {**q, "options": ["True", "False"]}
            qs.append({**q, "type": t, "points": int(q.get("points") or 1),
                       "seconds": int(q.get("seconds") or r.get("seconds") or (40 if INPUT[t] in ("text", "list", "order") else 20))})
        out.append({"name": r.get("name") or f"Round {i + 1}", "speed": bool(r.get("speed")), "evil": bool(r.get("evil")),
                    "joker": r.get("joker", True) is not False, "questions": qs})
    return out


def question_for_phone(q, reveal=False):
    """What the phone / TV may see (no answers until reveal)."""
    t = q["type"]
    out = {"type": t, "label": TYPES[t][0], "input": INPUT[t], "q": q.get("q", ""), "seconds": q["seconds"],
           "points": q["points"], "image": q.get("image"), "has_clip": bool(q.get("clip"))}
    if INPUT[t] == "choice":
        out["options"] = q.get("options") or []
    if INPUT[t] == "order":
        items = list(q.get("items") or [])
        rnd = random.Random(q.get("q", "") + "|".join(items))
        shuffled = items[:]
        for _ in range(5):
            rnd.shuffle(shuffled)
            if shuffled != items or len(items) < 2:
                break
        out["items"] = shuffled
    if t == "first_letter":
        out["letter"] = (str(q.get("answer") or "?").strip()[:1] or "?").upper()
    if t == "top_list":
        out["slots"] = len(q.get("answer") or [])
    if reveal:
        if INPUT[t] == "choice":
            out["answer"] = q.get("answer")
        elif INPUT[t] == "order":
            out["answer"] = q.get("items")
        else:
            out["answer"] = q.get("answer")
    return out


def mark(q, value, ms, clues_seen, rnd):
    """→ (correct True/False/None, points) for one team's answer, before round modifiers."""
    t, base = q["type"], q["points"]
    kind = INPUT[t]
    if value in (None, "", []):
        return False, 0
    ok = None
    pts = 0
    if kind == "choice":
        try:
            ok = int(value) == int(q.get("answer"))
        except (TypeError, ValueError):
            ok = False
        pts = base if ok else 0
    elif kind == "text":
        ok = text_match(value, q.get("answer"), q.get("accept"))
        pts = base if ok else 0
        if t in PROGRESSIVE and ok:
            n = max(1, len(q.get("clues") or []))
            pts = base * max(1, n - max(1, clues_seen) + 1)        # all clues seen → base; first clue → base × n
    elif kind == "number":
        try:
            v, want = float(value), float(q.get("answer"))
        except (TypeError, ValueError):
            return False, 0
        tol = float(q.get("tolerance") or 0)
        if t in NEAREST:
            return None, 0              # decided at reveal: closest team(s) win
        ok = abs(v - want) <= tol
        pts = (base * 2 if v == want else base) if ok else 0
    elif kind == "order":
        items = q.get("items") or []
        given = list(value) if isinstance(value, list) else []
        right = sum(1 for a, b in zip(given, items) if a == b)
        ok = right == len(items) and len(items) > 0
        pts = base * 2 if ok else (base if right >= max(1, len(items) // 2) else 0)
    elif kind == "list":
        wants = list(q.get("answer") or [])
        got = set()
        for g in (value if isinstance(value, list) else [value]):
            for i, w in enumerate(wants):
                if i not in got and text_match(g, w):
                    got.add(i)
                    break
        ok = bool(got)
        pts = base * len(got)
    elif kind == "buzz":
        return None, 0                  # the host marks the team that buzzed
    if ok and rnd.get("speed") and kind in ("choice", "text", "number"):
        frac = min(1.0, (ms / 1000.0) / max(1, q["seconds"]))
        pts = round(10 * base * (1 - frac / 2))
    if ok is False and rnd.get("evil"):
        pts = -base
    return ok, pts


def settle_nearest(q, answers):
    """Nearest wins: the closest team(s) get the points. Mutates + returns answers."""
    try:
        want = float(q.get("answer"))
    except (TypeError, ValueError):
        return answers
    scored = []
    for a in answers:
        try:
            scored.append((abs(float(a.value) - want), a.ms, a))
        except (TypeError, ValueError):
            a.correct, a.points = False, 0
    if not scored:
        return answers
    best = min(d for d, _, _ in scored)
    winners = [a for d, _, a in scored if d == best]
    if q["type"] == "tie_breaker" and len(winners) > 1:
        fastest = min(a.ms for a in winners)
        winners = [a for a in winners if a.ms == fastest]
    for _, _, a in scored:
        a.correct = a in winners
        a.points = q["points"] * (2 if (a in winners and best == 0) else 1) if a in winners else 0
    return answers


def total(team, rounds, answers):
    """A team's score: sum of answers (joker doubles their chosen round) + host bonus."""
    s = team.bonus
    for a in answers:
        p = a.points or 0
        if team.joker_round is not None and a.r == team.joker_round and p > 0 and rounds[a.r].get("joker", True):
            p *= 2
        s += p
    return s
