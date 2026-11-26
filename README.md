# WEESvibe

WEES's venue entertainment platform. It runs background music, music videos, audio messages and adverts, digital signage, live streams, games and pub quizzes for pubs, bars, cafés, gyms, shops and holiday parks. It is WEES's own take on Startle, Soundtrack and Xibo.

WEESvibe is a Django app (`vibe`) that runs inside the **WEES Support System (WSS)** at `support.wees.uk/vibe/`. Customers sign in at **https://vibe-live.wees.uk**. Each venue has a **Raspberry Pi 5 player**: an agent built on the Python standard library, mpv for audio, and a Chromium kiosk for the screens.

## What's in it

| Area | Features |
|---|---|
| Music | NAS library (WEES DJ `library.db`), paged browse/search with an FTS index (`browse_index.py`), album art for the whole library (`artwork.py`: Deezer → iTunes → embedded → video frame), playlist builder with auto-refresh, 33 ready-made playlist ideas, Spotify / Deezer / M3U / pasted-list import with nightly re-sync, blocked songs and artists, new-music share, music videos mixed in |
| Scheduling | Weekly schedule blocks per venue (volume, playlist, stream, layout, campaign, video mix %), overrides, morning download window |
| Messages & adverts | Audio messages every N songs, full-screen image and video adverts, campaigns and interrupts |
| Screens | Xibo-style layouts → regions → widgets (image, video, ticker, RSS, clock, weather, countdown, web page, now playing, stream, music video), designer, proof of play, screenshots and "watch live" |
| Streaming | Live radio or video streams in the schedule, listen-in through Icecast (`vibe-live.wees.uk/vibe-*`) |
| Games | 90/75-ball bingo with serial-numbered ticket books (print a range, play a range, check a serial, show the winner on the TV), music bingo, spin the wheel, raffle, higher or lower, **Play Your Cards Right** (TV show, the Gamble, pub knockout) |
| Quiz | 23 round types (multiple choice, picture, name that intro, guess the year, nearest wins, ordering, Who Am I?, connections, buzzers, top list, jackpot…). Teams join by QR on their phones with no app; auto-marking with host approval; jokers, speed and evil rounds; question packs from the WEES starter pack, Open Trivia DB (CC BY-SA, credited) and music rounds from the library |
| Access | WEES staff see every organisation (switcher + overview). Org roles: admin / manager / staff, optionally limited to certain venues. User manager for org admins |
| Licences | Product `weesvibe` on the WEES licence server: plans Music / Plus / Complete (+ 30-day trial), venue and player limits, feature gating, nightly sync |
| Portal | `vibe-live.wees.uk`: WEES-branded sign-in (2FA supported). Customers only ever reach WEESvibe |

## Layout

```
vibe/                 Django app (models, views, api, games, quiz, licence, importer, artwork, browse index…)
vibe/player/          Raspberry Pi player: weesvibe-player.py (v1.4.0), install.sh, web/ (screen renderer)
vibe/quiz_pack.json   WEES starter quiz pack
vibe/playlist_ideas.json  starter playlist recipes
templates/vibe/       all pages (app shell, studio, games, quiz, TV views, phone pages, print sheets, portal)
integration/          wss-integration.patch: the WSS-side hooks (settings, urls, middleware, scoping, modules, nav)
deploy/               prod patch scripts, systemd units (nightly job, Icecast), Caddy vibe-live block, Icecast TLS helper
```

## Installing into WSS

1. Copy `vibe/` and `templates/vibe/` into the WSS tree.
2. Apply `integration/wss-integration.patch`. On a prod copy whose `settings.py`, `urls.py` or `nav.py` has drifted from the repo, use `deploy/vibe_patch_prod.py` and `deploy/vibe_nav_patch.py`, which patch in place against anchors.
   - `INSTALLED_APPS += ["vibe"]`
   - `MIDDLEWARE`: add `vibe.portal.VibeHostMiddleware` before `accounts.middleware.OrgScopeMiddleware`
   - URLs: `path("vibe/", include("vibe.urls"))`, `path("api/vibe/", include("vibe.api_urls"))`
   - `accounts/modules.py`: module `vibe`. `accounts/scoping.py`: vibe `GROUP_PATHS`. `accounts/middleware.py`: WEESvibe-only users land on `/vibe/`
3. Add these to `.env` (no secrets in this repo):
   ```
   VIBE_LIBRARY_DB=/opt/wees-support/weesdj/data/library.db
   VIBE_PUBLIC_URL=https://vibe-live.wees.uk
   VIBE_ICECAST_SOURCE=icecast://source:<password>@vibe-live.wees.uk:8443
   VIBE_ICECAST_PUBLIC=https://vibe-live.wees.uk
   ALLOWED_HOSTS=…,vibe-live.wees.uk
   CSRF_TRUSTED_ORIGINS=…,https://vibe-live.wees.uk
   # optional: SPOTIFY_CLIENT_ID / SPOTIFY_CLIENT_SECRET (whole Spotify playlists, not just the first ~50 songs)
   ```
4. Run `manage.py migrate vibe`, restart WSS, then build the browse index:
   `manage.py shell -c "from vibe import browse_index; browse_index.build()"`
5. Install `deploy/systemd/vibe-nightly.{service,timer}`. It runs at 05:30 UK time: library rescan, playlist refresh, new music, browse index, linked playlists, licence sync, then 45 minutes of album art.
6. Caddy: install `deploy/caddy/vibe-live.Caddyfile`. It sends `/vibe-*` to Icecast and everything else to WSS on 127.0.0.1:8100.
7. Icecast for listen-in: `deploy/vibe-icecast-tls.sh`, plus `vibe-icecast.service` and `vibe-icecast-cert.{path,service,timer}`. Players push to Icecast's own TLS port 8443, because Caddy can't proxy source PUTs.
8. NAS: mount the Music-Videos share read-only at `/mnt/weescrate` (cifs, a read-only account).

Album art for the whole library (resumable; it runs for many hours):
`systemd-run --unit=vibe-artwork-full --uid=wees-support -p WorkingDirectory=/opt/wees-support -p Nice=10 -p IOSchedulingClass=idle venv/bin/python manage.py vibe_artwork --workers 8`

## Venue player

Run on a Pi 5 (Raspberry Pi OS Lite, 64-bit), using the install command from the venue page:

```
curl -fsSL "https://support.wees.uk/api/vibe/install.sh?token=<player token>" | sudo bash -s -- --audio=dacpro
```

The player updates itself whenever WSS advertises a new `AGENT_VERSION`.

## Tests

The tests live in `vibe/tests.py` and run inside WSS:

```
manage.py test vibe accounts portal licensing --keepdb
```

Building the test database takes about 4 minutes the first time, so use `--keepdb`. Run the tests with a clean environment, never the real `.env`.

## Legal notes built into the UI

- Paid pub bingo is exempt gaming: £5 maximum stake, all stakes returned as prizes, 18+ only, no linking between venues.
- Raffles are customer lotteries: £50 maximum prize, one draw per 7 days, no rollovers, and the required wording on the ticket.
- Card and casino-style games are for points only.
- Venues need their own PPL PRS licence (TheMusicLicence).
- Open Trivia DB questions are CC BY-SA 4.0 and are credited on the TV.

© WEES LTD
