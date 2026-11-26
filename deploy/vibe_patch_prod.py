"""Apply the WEESvibe wiring to production's own (drifted) settings.py, urls.py and nav.py.
Idempotent: skips any edit already present. Run from /opt/wees-support."""
import sys


def edit(path, old, new, marker):
    t = open(path).read()
    if marker in t:
        print(f"{path}: already has {marker!r}")
        return
    if t.count(old) != 1:
        sys.exit(f"{path}: anchor not found exactly once: {old[:60]!r}")
    open(path, "w").write(t.replace(old, new, 1))
    print(f"{path}: patched")


edit("support/settings.py", '    "pa",\n', '    "pa",\n    "vibe",\n', '    "vibe",\n')
edit("support/settings.py", 'MEDIA_ROOT = DATA_DIR / "media"\n', '''MEDIA_ROOT = DATA_DIR / "media"

# WEESvibe: the WEES library DB (WEES DJ scan) and where players send "listen in" audio (Icecast).
VIBE_LIBRARY_DB = config("VIBE_LIBRARY_DB", default=str(CODE_DIR / "weesdj" / "data" / "library.db"))
VIBE_ICECAST_SOURCE = config("VIBE_ICECAST_SOURCE", default="")   # icecast://source:password@host:port
VIBE_ICECAST_PUBLIC = config("VIBE_ICECAST_PUBLIC", default="")   # https://host:port (listeners)
''', "VIBE_LIBRARY_DB")
edit("support/urls.py", '    path("pa/", include("pa.urls")),', '''    path("vibe/", include("vibe.urls")),          # WEESvibe — venue background music + screens
    path("api/vibe/", include("vibe.api_urls")),  # WEESvibe player API (Raspberry Pi boxes, token auth)
    path("pa/", include("pa.urls")),''', 'include("vibe.urls")')
edit("portal/nav.py", '    ("PA", [  # WEES staff only', '''    ("WEESvibe", [  # venue background music + screens (customer module "vibe")
        ("Venues", "vibe:index", (), ("vibe:index", "vibe:site", "vibe:site_new", "vibe:site_edit")),
        ("Playlists", "vibe:playlists", (), ("vibe:playlists", "vibe:playlist", "vibe:playlist_new", "vibe:playlist_rebuild")),
        ("Messages & adverts", "vibe:messages", (), ("vibe:messages", "vibe:message_new", "vibe:message_edit")),
        ("Screens", "vibe:layouts", (), ("vibe:layouts", "vibe:layout", "vibe:campaign", "vibe:campaign_new",
                                         "vibe:interrupt_new", "vibe:interrupt_edit")),
        ("Media", "vibe:media", (), ("vibe:media",)),
        ("Live streams", "vibe:streams", (), ("vibe:streams",)),
        ("Player setup", "vibe:setup", (), ("vibe:setup",)),
    ]),
    ("PA", [  # WEES staff only''', '"WEESvibe", [')
