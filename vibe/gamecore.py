"""WEESvibe games engine: ticket generation, calling, win checks, wheel spins, draws, quiz steps.

Tickets are generated from (book seed, ticket number), so a book of 10,000 tickets stores nothing per
ticket and any ticket can be re-created to check it. Calls / spins / draws use the OS random source.

UK law notes surfaced in the UI (Gambling Act 2005): games played for points or free prizes need no
licence; paid bingo in pubs is "exempt gaming" (max £5 stake per person per game, all stakes back as
prizes, 18+, not linked between venues); raffles sold to customers are "customer lotteries"
(£50 max prize, one draw per 7 days, no rollovers). WEESvibe doesn't take money — it runs the game."""
import random
import secrets

_sys = random.SystemRandom()

# --- 90-ball (UK): 3 rows x 9 columns, 15 numbers, 5 per row; col 1 = 1–9, col 2 = 10–19 … col 9 = 80–90.

COL90 = [(1, 9)] + [(c * 10, c * 10 + 9) for c in range(1, 8)] + [(80, 90)]


def ticket90(seed, n):
    rng = random.Random(f"{seed}:{n}:90")
    for _ in range(500):
        counts = [1] * 9
        extra = 6
        while extra:
            c = rng.randrange(9)
            if counts[c] < 3:
                counts[c] += 1
                extra -= 1
        rows = [0, 0, 0]
        grid = [[None] * 9 for _ in range(3)]
        ok = True
        for c in sorted(range(9), key=lambda c: (-counts[c], rng.random())):
            free = [r for r in range(3) if rows[r] < 5]
            if len(free) < counts[c]:
                ok = False
                break
            free.sort(key=lambda r: (rows[r], rng.random()))
            for r in free[:counts[c]]:
                grid[r][c] = True
                rows[r] += 1
        if not ok or rows != [5, 5, 5]:
            continue
        for c in range(9):
            lo, hi = COL90[c]
            nums = sorted(rng.sample(range(lo, hi + 1), counts[c]))
            for r in range(3):
                if grid[r][c]:
                    grid[r][c] = nums.pop(0)
        return grid
    raise RuntimeError("couldn't make a 90-ball ticket")


# --- 75-ball: 5x5, B 1–15, I 16–30, N 31–45 (centre free), G 46–60, O 61–75.

def ticket75(seed, n):
    rng = random.Random(f"{seed}:{n}:75")
    cols = [sorted(rng.sample(range(c * 15 + 1, c * 15 + 16), 5)) for c in range(5)]
    grid = [[cols[c][r] for c in range(5)] for r in range(5)]
    grid[2][2] = 0          # free space
    return grid


# --- music bingo: 3x5 = 15 songs from the book's pool.

def ticket_music(seed, n, pool):
    rng = random.Random(f"{seed}:{n}:music")
    picks = rng.sample(list(pool), 15) if len(pool) >= 15 else list(pool)
    return [picks[r * 5:(r + 1) * 5] for r in range(3)]


def ticket(book, n):
    k = book.game.kind
    if k == "bingo75":
        return ticket75(book.seed, n)
    if k == "musicbingo":
        return ticket_music(book.seed, n, book.pool)
    return ticket90(book.seed, n)


# --- win checks ---------------------------------------------------------------------------------------

PATTERNS = {
    "bingo90": [("line", "One line"), ("two", "Two lines"), ("house", "Full house")],
    "bingo75": [("line", "Any line (row, column or diagonal)"), ("corners", "Four corners"), ("house", "Full house")],
    "musicbingo": [("line", "One line"), ("two", "Two lines"), ("house", "Full house")],
}


def check(kind, grid, called):
    """→ {"rows_done", "marked", "total", "line", "two", "house", "corners", "to_go"} for a ticket."""
    called = set(called)
    cells = [[v for v in row] for row in grid]
    if kind == "bingo75":
        hit = [[(v == 0 or v in called) for v in row] for row in cells]
        lines = sum(all(r) for r in hit) + sum(all(hit[r][c] for r in range(5)) for c in range(5))
        lines += all(hit[i][i] for i in range(5)) + all(hit[i][4 - i] for i in range(5))
        marked = sum(v for r in hit for v in r)
        return {"line": lines >= 1, "two": lines >= 2, "house": marked == 25, "rows_done": lines,
                "corners": hit[0][0] and hit[0][4] and hit[4][0] and hit[4][4], "marked": marked, "total": 25,
                "to_go": 25 - marked}
    nums = [[v for v in row if v not in (None, "")] for row in cells]
    rows_done = sum(all(v in called for v in row) for row in nums if row)
    total = sum(len(r) for r in nums)
    marked = sum(1 for r in nums for v in r if v in called)
    return {"line": rows_done >= 1, "two": rows_done >= 2, "house": marked == total, "rows_done": rows_done,
            "corners": False, "marked": marked, "total": total, "to_go": total - marked}


def wins(kind, pattern, result):
    return bool(result.get(pattern))


def winners(run, pattern=None, limit=50):
    """Every ticket in the run's range that has the pattern now (for staff to verify claims)."""
    if not run.book:
        return []
    book, called = run.book, run.state.get("called", [])
    pattern = pattern or run.state.get("pattern", "line")
    lo = run.serial_from or book.first
    hi = min(run.serial_to or book.last, lo + 20000)
    out = []
    for n in range(lo, hi + 1):
        if wins(run.game.kind, pattern, check(run.game.kind, ticket(book, n), called)):
            out.append(book.serial(n))
            if len(out) >= limit:
                break
    return out


# --- calling ------------------------------------------------------------------------------------------

def next_number(kind, called):
    top = 75 if kind == "bingo75" else 90
    left = [n for n in range(1, top + 1) if n not in set(called)]
    return _sys.choice(left) if left else None


CALLS90 = {
    1: "Kelly's eye", 2: "One little duck", 3: "Cup of tea", 4: "Knock at the door", 5: "Man alive",
    6: "Tom Mix", 7: "Lucky seven", 8: "Garden gate", 9: "Doctor's orders", 10: "Downing Street",
    11: "Legs eleven", 12: "One dozen", 13: "Unlucky for some", 14: "Valentine's day", 15: "Young and keen",
    16: "Sweet sixteen", 17: "Dancing queen", 18: "Coming of age", 19: "Goodbye teens", 20: "One score",
    21: "Key of the door", 22: "Two little ducks", 23: "Thee and me", 24: "Two dozen", 25: "Duck and dive",
    26: "Pick and mix", 27: "Gateway to heaven", 28: "Overweight", 29: "Rise and shine", 30: "Dirty Gertie",
    31: "Get up and run", 32: "Buckle my shoe", 33: "All the threes", 34: "Ask for more", 35: "Jump and jive",
    36: "Three dozen", 37: "More than eleven", 38: "Christmas cake", 39: "Steps", 40: "Naughty forty",
    41: "Time for fun", 42: "Winnie the Pooh", 43: "Down on your knees", 44: "Droopy drawers", 45: "Halfway there",
    46: "Up to tricks", 47: "Four and seven", 48: "Four dozen", 49: "PC", 50: "Half a century",
    51: "Tweak of the thumb", 52: "Danny La Rue", 53: "Here comes Herbie", 54: "Clean the floor", 55: "Snakes alive",
    56: "Shotts Bus", 57: "Heinz varieties", 58: "Make them wait", 59: "Brighton line", 60: "Five dozen",
    61: "Bakers bun", 62: "Turn the screw", 63: "Tickle me 63", 64: "Red raw", 65: "Old age pension",
    66: "Clickety click", 67: "Stairway to heaven", 68: "Saving grace", 69: "Either way up", 70: "Three score and ten",
    71: "Bang on the drum", 72: "Six dozen", 73: "Queen bee", 74: "Candy store", 75: "Strive and strive",
    76: "Trombones", 77: "Sunset strip", 78: "39 more steps", 79: "One more time", 80: "Eight and blank",
    81: "Stop and run", 82: "Straight on through", 83: "Time for tea", 84: "Seven dozen", 85: "Staying alive",
    86: "Between the sticks", 87: "Torquay in Devon", 88: "Two fat ladies", 89: "Nearly there", 90: "Top of the shop",
}


def call_name(kind, n):
    if kind == "bingo75":
        return f"{'BINGO'[(n - 1) // 15]} {n}"
    return CALLS90.get(n, "")


# --- wheel / draw / higher-or-lower -----------------------------------------------------------------------

DEFAULT_WHEEL = [{"label": "Free drink", "colour": "#7c5cff", "weight": 1},
                 {"label": "Spin again", "colour": "#ff4f9a", "weight": 2},
                 {"label": "Free chips", "colour": "#14b8a6", "weight": 2},
                 {"label": "Unlucky!", "colour": "#f59e0b", "weight": 3},
                 {"label": "Pick the next song", "colour": "#3b82f6", "weight": 2},
                 {"label": "Shot on the house", "colour": "#ef4444", "weight": 1}]


def spin(segments):
    segs = segments or DEFAULT_WHEEL
    weights = [max(0.0, float(1 if s.get("weight") in (None, "") else s["weight"])) for s in segs]
    if not any(weights):
        weights = [1] * len(segs)
    i = _sys.choices(range(len(segs)), weights=weights)[0]
    return i, secrets.token_hex(4)


def draw(lo, hi, already):
    taken = set(already)
    left = hi - lo + 1 - len([x for x in taken if lo <= x <= hi])
    if left <= 0:
        return None
    if hi - lo < 200000:
        pool = [n for n in range(lo, hi + 1) if n not in taken]
        return _sys.choice(pool)
    while True:
        n = _sys.randint(lo, hi)
        if n not in taken:
            return n


SUITS = "♠♥♦♣"
RANKS = ["A", "2", "3", "4", "5", "6", "7", "8", "9", "10", "J", "Q", "K"]


def new_deck():
    d = [f"{r}{s}" for s in SUITS for r in RANKS]
    _sys.shuffle(d)
    return d


def card_value(c):
    return RANKS.index(c[:-1]) + 1


# --- Play Your Cards Right (UK TV format; points only, never money) ------------------------------------------
# show: two teams, rows of 5 (3 in a deciding game), survey question wins control, change the first card,
#       freeze, a wrong call or a PAIR sends the row back to the frozen card and the other team gets a free go.
# gamble: one player, 200 points, 7 cards (3 + 3 + 1), +200 before row 2, bets min 50 in 50s, top card ≥ half.
# knockout: whole room stands; hands on head = higher, on bum = lower; wrong (or a pair) sits down.

def pycr_compare(prev, new, call):
    """→ "right", "wrong" or "pair" (ace high)."""
    a, b = card_value_high(prev), card_value_high(new)
    if a == b:
        return "pair"
    return "right" if (b > a) == (call == "higher") else "wrong"


def card_value_high(c):
    v = card_value(c)
    return 14 if v == 1 else v


def pycr_new_show(cfg, names=("Team A", "Team B"), deciding=False):
    deck = new_deck()
    n = 3 if deciding else int(cfg.get("cards") or 5)
    return {"mode": "show", "cards": n, "deck": deck[2:], "control": None, "free_go": False, "qnum": 0,
            "teams": [{"name": names[0], "row": [deck[0]], "frozen": 0, "wins": 0},
                      {"name": names[1], "row": [deck[1]], "frozen": 0, "wins": 0}],
            "game_no": 1, "flip": None, "banner": "", "winner": None, "survey": None}


def pycr_new_gamble(cfg, player="Contestant"):
    deck = new_deck()
    return {"mode": "gamble", "player": player, "points": int(cfg.get("start_points") or 200), "deck": deck[1:],
            "row": [deck[0]], "flip": None, "banner": "", "done": False, "changed": [], "star": cfg.get("star_prize", "")}


def pycr_new_knockout(cfg):
    deck = new_deck()
    return {"mode": "knockout", "deck": deck[1:], "row": [deck[0]], "standing": None, "history": [],
            "max": int(cfg.get("knockout_cards") or 10), "pending": None, "banner": ""}


def _draw(st):
    if not st.get("deck"):
        st["deck"] = new_deck()
    return st["deck"].pop(0)


GAMBLE_ROW_STARTS = (0, 3, 6)       # card index where each row (3, 3, 1) begins


def pycr_act(st, act, P, cfg):
    """Apply a host action to the cards state. Returns a message for the host (or "")."""
    import time as _t
    mode = st.get("mode")
    st["flip"] = None
    if mode == "show":
        if act == "c_survey":
            try:
                ans, guess = int(P.get("answer")), int(P.get("guess"))
            except (TypeError, ValueError):
                return "Enter the survey answer and the guess."
            g = int(P.get("guesser") or 0)
            call = P.get("call")
            exact = ans == guess
            right = (ans > guess) if call == "higher" else (ans < guess)
            st["control"] = (1 - g) if (right and not exact) else g
            st["free_go"] = False
            st["qnum"] = st.get("qnum", 0) + 1
            st["survey"] = {"q": (P.get("q") or "")[:140], "answer": ans, "guess": guess, "call": call, "exact": exact}
            st["banner"] = ("Spot on! 🍾 " if exact else "") + f"{st['teams'][st['control']]['name']} take control"
            return ""
        if act == "c_control":
            st["control"], st["free_go"] = int(P.get("team") or 0), False
            st["banner"] = f"{st['teams'][st['control']]['name']} — play or pass?"
            return ""
        c = st.get("control")
        if c is None and act in ("c_change", "c_call", "c_freeze"):
            return "Give a team control first (survey question or tap a team)."
        if c is not None:
            t = st["teams"][c]
        if act == "c_change":
            if st.get("free_go"):
                return "No card change on a free go."
            if len(t["row"]) - 1 != t["frozen"]:
                return "You can only change the card you're sitting on before calling."
            t["row"][-1] = _draw(st)
            st["banner"] = "New card!"
            return ""
        if act == "c_freeze":
            if len(t["row"]) - 1 <= t["frozen"]:
                return "Make at least one right call before freezing."
            t["frozen"] = len(t["row"]) - 1
            st["control"], st["free_go"] = None, False
            st["banner"] = f"{t['name']} freeze!"
            return ""
        if act == "c_call":
            call = "higher" if P.get("call") == "higher" else "lower"
            new = _draw(st)
            res = pycr_compare(t["row"][-1], new, call)
            st["flip"] = {"team": c, "card": new, "call": call, "result": res, "id": _t.time()}
            if res == "right":
                t["row"].append(new)
                if len(t["row"]) >= st["cards"]:
                    t["wins"] += 1
                    st["winner"], st["control"] = c, None
                    st["banner"] = f"{t['name']} win the game! {cfg.get('bonus_label') or 'Brucie bonus!'}"
                else:
                    st["banner"] = call.capitalize() + "! ✔"
            else:
                t["row"] = t["row"][:t["frozen"] + 1]
                other = 1 - c
                st["control"], st["free_go"] = other, True
                st["banner"] = ("You get nothing for a pair — not in this game! " if res == "pair" else "Ooh! ") + \
                    f"Free go for {st['teams'][other]['name']}"
            return ""
        if act == "c_next_game":
            wins = [t["wins"] for t in st["teams"]]
            names = [t["name"] for t in st["teams"]]
            deciding = wins == [1, 1]
            new = pycr_new_show(cfg, names, deciding=deciding)
            for i in (0, 1):
                new["teams"][i]["wins"] = wins[i]
            new["game_no"] = st.get("game_no", 1) + 1
            new["banner"] = "Deciding game — 3 cards!" if deciding else f"Game {new['game_no']}"
            st.clear()
            st.update(new)
            return ""
        if act == "c_names":
            for i in (0, 1):
                if P.get(f"name{i}"):
                    st["teams"][i]["name"] = P[f"name{i}"][:30]
            return ""
    if mode == "gamble":
        i = len(st["row"]) - 1
        if act == "g_change":
            if i not in GAMBLE_ROW_STARTS or i in st.get("changed", []):
                return "You can change the first card of each row once."
            st["row"][-1] = _draw(st)
            st["changed"] = st.get("changed", []) + [i]
            return ""
        if act == "g_question":
            st["points"] = max(0, st["points"] + (50 if P.get("right") == "1" else -50))
            return ""
        if act == "g_bet":
            if st.get("done"):
                return "The round is over."
            try:
                bet = int(P.get("bet") or 0)
            except ValueError:
                return "Bet in 50s."
            top = len(st["row"]) == 7
            if bet < 50 or bet % 50 or bet > st["points"]:
                return f"Bet at least 50, in 50s, up to {st['points']}."
            if top and bet * 2 < st["points"] and not cfg.get("double_or_bust"):
                return "On the top card you must bet at least half."
            new = _draw(st)
            call = "higher" if P.get("call") == "higher" else "lower"
            res = pycr_compare(st["row"][-1], new, call)
            if res == "pair" and not cfg.get("pair_loses", True):
                res = "push"
            st["points"] += bet if res == "right" else (0 if res == "push" else -bet)
            st["row"].append(new)
            st["flip"] = {"card": new, "call": call, "result": res, "bet": bet, "id": _t.time()}
            if len(st["row"]) == 4:
                st["points"] += int(cfg.get("row_bonus") or 200)
                st["banner"] = f"+{int(cfg.get('row_bonus') or 200)} points — on to the next row!"
            else:
                st["banner"] = {"right": f"+{bet}!", "wrong": f"−{bet}", "pair": "A pair — you lose your bet!", "push": "A pair — no loss"}[res]
            if st["points"] <= 0 or len(st["row"]) >= 8:
                st["done"] = True
                star = cfg.get("star_prize") or "the star prize"
                st["banner"] = (f"🏆 {st['points']} points — {star}!" if st["points"] >= int(cfg.get("star_points") or 4000)
                                else f"Final score: {st['points']} points — what do points make? Prizes!")
            return ""
    if mode == "knockout":
        if act == "k_deal":
            if len(st["row"]) >= st["max"] + 1:
                return "That was the last card."
            st["pending"] = {"card": _draw(st), "at": _t.time() + int(cfg.get("countdown") or 6)}
            st["banner"] = "Hands on HEAD for higher · Hands on BUM for lower!"
            return ""
        if act == "k_reveal" or (st.get("pending") and _t.time() >= st["pending"]["at"]):
            p = st.get("pending")
            if p:
                prev = st["row"][-1]
                st["row"].append(p["card"])
                a, b = card_value_high(prev), card_value_high(p["card"])
                st["last"] = "pair" if a == b else ("higher" if b > a else "lower")
                st["pending"] = None
                st["banner"] = {"pair": "A PAIR! Everybody sits down 😱", "higher": "It's HIGHER! Hands on bums — sit down!",
                                "lower": "It's LOWER! Hands on heads — sit down!"}[st["last"]]
            return ""
        if act == "k_standing":
            try:
                n = max(0, int(P.get("n")))
            except (TypeError, ValueError):
                return ""
            st["standing"] = n
            st["history"] = (st.get("history") or []) + [n]
            if n <= 1:
                st["banner"] = "🏆 We have a winner!" if n == 1 else "Everyone's out — redeal!"
            return ""
        if act == "k_reset":
            st.clear()
            st.update(pycr_new_knockout(cfg))
            return ""
    return ""


def pycr_public(st):
    """Hide the deck (and a knockout card until its countdown ends)."""
    import time as _t
    out = {k: v for k, v in st.items() if k != "deck"}
    p = st.get("pending")
    if p:
        out["pending"] = {"in": max(0, round(p["at"] - _t.time(), 1))}
    out["left"] = len(st.get("deck") or [])
    return out
