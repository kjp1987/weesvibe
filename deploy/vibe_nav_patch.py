"""WEESvibe in the WEES menu for WEES staff; its own menu group only for customers. Idempotent.
Usage: python3 vibe_nav_patch.py path/to/portal/nav.py"""
import sys

p = sys.argv[1]
t = open(p).read()


def sub(old, new, marker):
    global t
    if marker in t:
        print("already:", marker)
        return
    if t.count(old) != 1:
        sys.exit(f"anchor not found once: {old[:70]!r}")
    t = t.replace(old, new, 1)
    print("patched:", marker)


# 1) Staff see WEESvibe in the WEES menu (next to WEES DJ on prod; first in the repo).
if '("WEES", [("WEES DJ", "weesdj:dashboard", ("weesdj",), ())]' in t:
    sub('("WEES", [("WEES DJ", "weesdj:dashboard", ("weesdj",), ())]',
        '("WEES", [("WEES DJ", "weesdj:dashboard", ("weesdj",), ()), ("WEESvibe", "vibe:index", ("vibe",), ())]',
        '("WEESvibe", "vibe:index", ("vibe",), ())')
else:
    sub('("WEES", [(label, f"wees:{slug}", (), ()) for slug, label, _ in WEES_PRODUCTS], "staff"),',
        '("WEES", [("WEESvibe", "vibe:index", ("vibe",), ())]\n'
        '             + [(label, f"wees:{slug}", (), ()) for slug, label, _ in WEES_PRODUCTS], "staff"),',
        '("WEESvibe", "vibe:index", ("vibe",), ())')

# 2) The standalone WEESvibe group is for customers only (WEES staff use the WEES menu).
sub('''        ("Player setup", "vibe:setup", (), ("vibe:setup",)),
    ]),''', '''        ("Player setup", "vibe:setup", (), ("vibe:setup",)),
    ], "customer"),''', '], "customer"),')

# 3) nav(): skip "customer" groups for WEES staff.
sub('''        if len(entry) == 3 and entry[2] == "staff" and not (user.is_superuser or user.is_wees_staff):
            continue''', '''        if len(entry) == 3 and entry[2] == "staff" and not (user.is_superuser or user.is_wees_staff):
            continue
        if len(entry) == 3 and entry[2] == "customer" and (user.is_superuser or user.is_wees_staff):
            continue  # customer-facing group; WEES staff reach it from the WEES menu''', 'entry[2] == "customer"')

open(p, "w").write(t)
