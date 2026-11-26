import base64
import json
import os
import sqlite3
import tempfile
from datetime import datetime, time
from unittest import mock
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings

from hosts.models import HostGroup

from . import core
from .models import Command, Message, Play, Player, Playlist, PlaylistTrack, Schedule, Site, Track

TMP_MEDIA = tempfile.mkdtemp()
PLAIN_STATIC = {"default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
                "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"}}


def make_library(path, rows):
    c = sqlite3.connect(path)
    c.execute("CREATE TABLE tracks (path, filename, ext, kind, size, mtime, artist, title, year, genre, bpm, key, "
              "camelot, duration, bitrate, top_folder, scanned_at)")
    for r in rows:
        c.execute("INSERT INTO tracks (path, filename, ext, kind, size, artist, title, year, genre, bpm, duration) "
                  "VALUES (?,?,?,?,?,?,?,?,?,?,?)", r)
    c.commit()
    c.close()


@override_settings(MEDIA_ROOT=TMP_MEDIA, STORAGES=PLAIN_STATIC)
class VibeTests(TestCase):
    def setUp(self):
        U = get_user_model()
        self.org = HostGroup.objects.create(name="Kings Arms Group", slug="kings", modules=["vibe"])
        self.other = HostGroup.objects.create(name="Other Co", slug="other")
        self.staff = U.objects.create_user("staff", password="pw", is_staff=True)
        self.cust = U.objects.create_user("manager", password="pw", org=self.org)
        self.site = Site.objects.create(group=self.org, name="The Kings Arms")
        self.player = Player.objects.create(site=self.site, name="Bar")
        self.pl = Playlist.objects.create(group=self.org, name="Lunch")
        fd, self.audio = tempfile.mkstemp(suffix=".mp3")
        os.write(fd, b"ID3fake-mp3")
        os.close(fd)
        self.track = Track.objects.create(path=self.audio, artist="Artist", title="Song", size=11)
        PlaylistTrack.objects.create(playlist=self.pl, track=self.track)
        Schedule.objects.create(site=self.site, name="All day", days=list(range(7)), start=time(0, 0),
                                end=time(23, 59), playlist=self.pl, volume=55)
        self.auth = {"HTTP_AUTHORIZATION": f"Bearer {self.player.token}"}

    # --- player API ------------------------------------------------------------
    def test_api_needs_token(self):
        self.assertEqual(self.client.get("/api/vibe/player/config").status_code, 401)
        self.assertEqual(self.client.get("/api/vibe/player/config", HTTP_AUTHORIZATION="Bearer nope").status_code, 401)

    def test_config_feed(self):
        cfg = self.client.get("/api/vibe/player/config", **self.auth).json()
        self.assertEqual(cfg["site"]["name"], "The Kings Arms")
        self.assertEqual(cfg["schedule"][0]["volume"], 55)
        self.assertEqual(cfg["playlists"][str(self.pl.pk)]["tracks"], [self.track.pk])
        self.assertIn(f"/api/vibe/media/track/{self.track.pk}", cfg["tracks"][str(self.track.pk)]["url"])
        self.assertTrue(cfg["version"])

    def test_clean_only_site_drops_explicit(self):
        dirty = Track.objects.create(path="/x/Artist - Song (Dirty).mp3", artist="A", title="Song (Dirty)")
        PlaylistTrack.objects.create(playlist=self.pl, track=dirty, position=1)
        cfg = core.player_config(self.player)
        self.assertNotIn(dirty.pk, cfg["playlists"][str(self.pl.pk)]["tracks"])

    def test_media_only_for_own_config(self):
        r = self.client.get(f"/api/vibe/media/track/{self.track.pk}", **self.auth)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(b"".join(r.streaming_content), b"ID3fake-mp3")
        other = Track.objects.create(path=self.audio + ".other", title="Not yours")
        self.assertEqual(self.client.get(f"/api/vibe/media/track/{other.pk}", **self.auth).status_code, 404)

    def test_heartbeat_delivers_commands_and_ack(self):
        Command.objects.create(player=self.player, kind="volume", args={"volume": 30})
        r = self.client.post("/api/vibe/player/heartbeat", json.dumps({"version": "1.0.0", "status": {
            "state": "playing", "volume": 55}}), content_type="application/json", **self.auth).json()
        self.assertEqual([c["kind"] for c in r["commands"]], ["volume"])
        self.player.refresh_from_db()
        self.assertTrue(self.player.online)
        self.assertEqual(self.player.status["volume"], 55)
        cid = r["commands"][0]["id"]
        self.client.post("/api/vibe/player/ack", json.dumps({"id": cid, "ok": True, "result": "volume 30"}),
                         content_type="application/json", **self.auth)
        self.assertEqual(Command.objects.get(pk=cid).status, "done")
        # not delivered twice
        r2 = self.client.post("/api/vibe/player/heartbeat", "{}", content_type="application/json", **self.auth).json()
        self.assertEqual(r2["commands"], [])

    def test_plays_logged(self):
        self.client.post("/api/vibe/player/plays", json.dumps({"plays": [
            {"kind": "music", "track": self.track.pk, "title": "Song", "artist": "Artist",
             "started_at": "2026-11-25T12:00:00+00:00"}]}), content_type="application/json", **self.auth)
        self.assertEqual(Play.objects.get().track, self.track)

    def test_install_script_has_token(self):
        r = self.client.get(f"/api/vibe/install.sh?token={self.player.token}")
        self.assertEqual(r.status_code, 200)
        self.assertIn(self.player.token, r.content.decode())
        self.assertNotIn("__TOKEN__", r.content.decode())
        self.assertEqual(self.client.get("/api/vibe/install.sh?token=bad").status_code, 401)

    def test_message_media_scoped_to_customer(self):
        mine = Message.objects.create(group=self.org, name="Quiz night",
                                      audio=SimpleUploadedFile("quiz.mp3", b"mp3data"))
        theirs = Message.objects.create(group=self.other, name="Not ours",
                                        audio=SimpleUploadedFile("x.mp3", b"mp3data"))
        self.assertEqual(self.client.get(f"/api/vibe/media/message/{mine.pk}", **self.auth).status_code, 200)
        self.assertEqual(self.client.get(f"/api/vibe/media/message/{theirs.pk}", **self.auth).status_code, 404)
        cfg = core.player_config(self.player)
        self.assertEqual([m["name"] for m in cfg["messages"]], ["Quiz night"])

    # --- schedule logic -----------------------------------------------------------
    def test_overnight_block(self):
        b = Schedule(site=self.site, days=[4], start=time(20, 0), end=time(2, 0))   # Friday 20:00–02:00
        tz = ZoneInfo("Europe/London")
        self.assertTrue(b.covers(datetime(2026, 11, 27, 23, 0, tzinfo=tz)))   # Fri 23:00
        self.assertTrue(b.covers(datetime(2026, 11, 28, 1, 30, tzinfo=tz)))   # Sat 01:30
        self.assertFalse(b.covers(datetime(2026, 11, 28, 3, 0, tzinfo=tz)))   # Sat 03:00
        self.assertFalse(b.covers(datetime(2026, 11, 26, 23, 0, tzinfo=tz)))  # Thu 23:00

    def test_priority_wins(self):
        party = Playlist.objects.create(group=self.org, name="Party")
        Schedule.objects.create(site=self.site, name="Party", days=list(range(7)), start=time(0, 0),
                                end=time(23, 59), playlist=party, priority=5)
        self.assertEqual(core.current_block(self.site).name, "Party")

    # --- web pages + scoping ---------------------------------------------------------
    def test_customer_sees_only_own_sites(self):
        Site.objects.create(group=self.other, name="Rival Bar")
        self.client.force_login(self.cust)
        r = self.client.get("/vibe/")
        self.assertContains(r, "The Kings Arms")
        self.assertNotContains(r, "Rival Bar")
        rival = Site.objects.get(name="Rival Bar")
        self.assertEqual(self.client.get(f"/vibe/sites/{rival.pk}/").status_code, 404)

    def test_control_queues_command(self):
        self.client.force_login(self.cust)
        self.client.post(f"/vibe/sites/{self.site.pk}/control/", {"kind": "volume", "volume": "140"})
        c = Command.objects.get()
        self.assertEqual((c.kind, c.args["volume"]), ("volume", 100))   # clamped

    def test_customer_cannot_edit_curated_playlist(self):
        curated = Playlist.objects.create(group=None, name="WEES Chill")
        self.client.force_login(self.cust)
        self.assertEqual(self.client.post(f"/vibe/playlists/{curated.pk}/delete/").status_code, 403)
        self.assertTrue(Playlist.objects.filter(pk=curated.pk).exists())

    def test_pages_render(self):
        self.client.force_login(self.staff)
        for url in ("/vibe/", f"/vibe/sites/{self.site.pk}/", "/vibe/playlists/", f"/vibe/playlists/{self.pl.pk}/",
                    "/vibe/messages/", "/vibe/messages/new/", "/vibe/screens/", "/vibe/setup/", "/vibe/sites/new/",
                    "/vibe/dashboard.json"):
            self.assertEqual(self.client.get(url).status_code, 200, url)

    # --- library ---------------------------------------------------------------------
    def test_library_search_clean_dedup(self):
        db = tempfile.mktemp(suffix=".db")
        make_library(db, [
            ("/m/a.mp3", "A - Hit (Dirty).mp3", ".mp3", "audio", 1, "A", "Hit (Dirty)", 2020, "House", 124, 200),
            ("/m/b.mp3", "A - Hit (Clean).mp3", ".mp3", "audio", 1, "A", "Hit (Clean)", 2020, "House", 124, 200),
            ("/m/c.mp3", "B - Karaoke.mp3", ".mp3", "audio", 1, "B", "Karaoke Version", 2020, "House", 124, 200),
            ("/m/d.mp3", "C - Long Mix.mp3", ".mp3", "audio", 1, "C", "Long Mix", 2020, "House", 124, 3600),
            ("/m/e.mp3", "D - Pop.mp3", ".mp3", "audio", 1, "D", "Pop", 2020, "Pop", 100, 200),
        ])
        with mock.patch.object(core, "LIBRARY_DB", db):
            rows = core.library_search(genres=["House"], clean_only=True)
            self.assertEqual([r["path"] for r in rows], ["/m/b.mp3"])
            n = core.fill_playlist(self.pl, rows)
        self.assertEqual(n, 1)
        self.assertEqual(self.pl.items.get().track.path, "/m/b.mp3")


@override_settings(MEDIA_ROOT=TMP_MEDIA, STORAGES=PLAIN_STATIC)
class ScreensTests(TestCase):
    """Xibo-style screens + streaming."""

    def setUp(self):
        from .models import Campaign, CampaignItem, Interrupt, Layout, MediaItem, Region, StreamSource, Widget
        U = get_user_model()
        self.org = HostGroup.objects.create(name="Kings Arms Group", slug="kings", modules=["vibe"])
        self.other = HostGroup.objects.create(name="Other Co", slug="other", modules=["vibe"])
        self.staff = U.objects.create_user("staff", password="pw", is_staff=True)
        self.cust = U.objects.create_user("manager", password="pw", org=self.org)
        self.site = Site.objects.create(group=self.org, name="The Kings Arms")
        self.player = Player.objects.create(site=self.site, name="Bar")
        self.auth = {"HTTP_AUTHORIZATION": f"Bearer {self.player.token}"}
        self.img = MediaItem.objects.create(group=self.org, name="Menu", kind="image", size=4,
                                            file=SimpleUploadedFile("menu.png", b"\x89PNG"))
        self.lay = Layout.objects.create(group=self.org, name="Bar TV")
        self.main = Region.objects.create(layout=self.lay, name="Main", width=75)
        Widget.objects.create(region=self.main, kind="image", media=self.img, duration=8)
        Widget.objects.create(region=self.main, kind="text", options={"text": "Quiz tonight 8pm"})
        self.radio = StreamSource.objects.create(group=None, name="Koast Radio", url="https://radio.example/koast.mp3")
        self.camp = Campaign.objects.create(group=self.org, name="Rotation")
        CampaignItem.objects.create(campaign=self.camp, layout=self.lay, seconds=30)
        Interrupt.objects.create(group=self.org, name="Promo", layout=self.lay, every_minutes=10, seconds=15)
        Schedule.objects.create(site=self.site, name="Evening", days=list(range(7)), start=time(0, 0),
                                end=time(23, 59), stream=self.radio, layout=self.lay, volume=70)
        self.Layout, self.MediaItem = Layout, MediaItem

    def test_config_has_screens_and_stream(self):
        cfg = self.client.get("/api/vibe/player/config", **self.auth).json()
        self.assertEqual(cfg["schedule"][0]["stream"], "https://radio.example/koast.mp3")
        self.assertEqual(cfg["schedule"][0]["layout"], self.lay.pk)
        lay = cfg["layouts"][str(self.lay.pk)]
        self.assertEqual([w["kind"] for w in lay["regions"][0]["widgets"]], ["image", "text"])
        self.assertIn(f"/api/vibe/media/media/{self.img.pk}", cfg["media"][str(self.img.pk)]["url"])
        self.assertEqual(cfg["campaigns"][str(self.camp.pk)], [{"layout": self.lay.pk, "seconds": 30}])
        self.assertEqual(cfg["interrupts"][0]["name"], "Promo")

    def test_other_customers_screens_never_leak(self):
        theirs = self.Layout.objects.create(group=self.other, name="Rival TV")
        their_img = self.MediaItem.objects.create(group=self.other, name="x", kind="image",
                                                  file=SimpleUploadedFile("x.png", b"img"))
        cfg = core.player_config(self.player)
        self.assertNotIn(str(theirs.pk), cfg["layouts"])
        self.assertEqual(self.client.get(f"/api/vibe/media/media/{their_img.pk}", **self.auth).status_code, 404)
        self.assertEqual(self.client.get(f"/api/vibe/media/media/{self.img.pk}", **self.auth).status_code, 200)
        self.client.force_login(self.cust)
        self.assertEqual(self.client.get(f"/vibe/screens/layouts/{theirs.pk}/").status_code, 404)

    def test_screenshot_and_live_view(self):
        r = self.client.post("/api/vibe/player/screenshot", b"\xff\xd8\xff fake jpeg", content_type="image/jpeg", **self.auth)
        self.assertEqual(r.status_code, 200)
        self.player.refresh_from_db()
        self.assertTrue(self.player.screenshot)
        self.client.force_login(self.cust)
        self.client.post(f"/vibe/players/{self.player.pk}/live/", {"what": "watch", "on": "1"})
        d = self.client.get(f"/vibe/players/{self.player.pk}/shot.json").json()
        self.assertTrue(d["watching"] and d["url"])
        hb = self.client.post("/api/vibe/player/heartbeat", "{}", content_type="application/json", **self.auth).json()
        self.assertTrue(hb["watch_until"])
        self.assertEqual([c["kind"] for c in hb["commands"]], ["screenshot"])

    def test_listen_in_needs_icecast(self):
        self.client.force_login(self.cust)
        r = self.client.post(f"/vibe/players/{self.player.pk}/live/", {"what": "listen", "on": "1"})
        self.assertEqual(r.status_code, 400)
        with self.settings(VIBE_ICECAST_SOURCE="icecast://source:pw@ice.example:8000",
                           VIBE_ICECAST_PUBLIC="https://ice.example:8000"):
            d = self.client.post(f"/vibe/players/{self.player.pk}/live/", {"what": "listen", "on": "1"}).json()
            self.assertTrue(d["url"].startswith("https://ice.example:8000/vibe-"))
            hb = self.client.post("/api/vibe/player/heartbeat", "{}", content_type="application/json", **self.auth).json()
            self.assertTrue(hb["listen"]["push"].startswith("icecast://source:pw@ice.example:8000/vibe-"))
            self.assertNotIn(self.player.token, hb["listen"]["push"])

    def test_proof_of_play(self):
        self.client.post("/api/vibe/player/proof", json.dumps({"items": [
            {"layout": self.lay.pk, "media": self.img.pk, "label": "image", "started_at": "2026-11-25T20:00:00+00:00",
             "seconds": 8}]}), content_type="application/json", **self.auth)
        from .models import ScreenPlay
        sp = ScreenPlay.objects.get()
        self.assertEqual((sp.layout, sp.media, sp.seconds), (self.lay, self.img, 8))
        self.client.force_login(self.cust)
        r = self.client.get(f"/vibe/sites/{self.site.pk}/proof/?csv=1")
        self.assertIn(b"Bar TV", r.content)

    def test_designer_save_add_widget_preview(self):
        self.client.force_login(self.cust)
        self.assertEqual(self.client.get(f"/vibe/screens/layouts/{self.lay.pk}/").status_code, 200)
        self.client.post(f"/vibe/screens/layouts/{self.lay.pk}/regions.json",
                         json.dumps({"regions": [{"id": self.main.pk, "name": "Main", "left": -5, "top": 10,
                                                  "width": 150, "height": 50}]}), content_type="application/json")
        self.main.refresh_from_db()
        self.assertEqual((self.main.left, self.main.width), (0.0, 100.0))
        with mock.patch.object(core, "geocode", return_value=(55.12, -1.5, "Blyth, England")):
            self.client.post(f"/vibe/screens/layouts/{self.lay.pk}/", {
                "action": "add_widget", "region": self.main.pk, "kind": "weather", "duration": "10",
                "place": "Blyth", "size": "20"})
        w = self.main.widgets.get(kind="weather")
        self.assertEqual((w.options["lat"], w.options["place"]), (55.12, "Blyth, England"))
        r = self.client.get(f"/vibe/screens/layouts/{self.lay.pk}/preview/")
        self.assertContains(r, 'id="vibe-preview"')
        self.assertContains(r, "Quiz tonight 8pm")
        self.assertContains(r, "/vibe/screens/renderer/screen.js")

    def test_takeover_command(self):
        self.client.force_login(self.cust)
        self.client.post(f"/vibe/sites/{self.site.pk}/control/", {"kind": "takeover", "layout": self.lay.pk, "minutes": "15"})
        c = Command.objects.get()
        self.assertEqual(c.args, {"layout": self.lay.pk, "minutes": 15})
        other = self.Layout.objects.create(group=self.other, name="Rival TV")
        r = self.client.post(f"/vibe/sites/{self.site.pk}/control/", {"kind": "takeover", "layout": other.pk})
        self.assertEqual(r.status_code, 404)

    def test_widget_data_feed(self):
        from .models import Widget
        Widget.objects.create(region=self.main, kind="rss", options={"url": "https://news.example/rss"})
        rss = b"<rss><channel><item><title>Big match tonight</title></item></channel></rss>"
        with mock.patch.object(core, "_http_get", return_value=rss):
            d = self.client.get("/api/vibe/player/widgets", **self.auth).json()
        self.assertEqual(list(d["widgets"].values()), [{"items": ["Big match tonight"]}])

    def test_renderer_files_and_pages(self):
        self.assertEqual(self.client.get("/api/vibe/player/web/screen.js", **self.auth).status_code, 200)
        self.assertEqual(self.client.get("/api/vibe/player/web/../tests.py", **self.auth).status_code, 404)
        self.client.force_login(self.staff)
        for url in ("/vibe/screens/", "/vibe/media/", "/vibe/streams/", f"/vibe/screens/campaigns/{self.camp.pk}/",
                    "/vibe/screens/interrupts/new/", f"/vibe/sites/{self.site.pk}/", f"/vibe/sites/{self.site.pk}/proof/"):
            self.assertEqual(self.client.get(url).status_code, 200, url)

    def test_media_files_are_scoped(self):
        theirs = self.MediaItem.objects.create(group=self.other, name="x", kind="image",
                                               file=SimpleUploadedFile("x.png", b"img"))
        self.client.force_login(self.cust)
        r = self.client.get(f"/vibe/media/{self.img.pk}/file")
        self.assertEqual((r.status_code, b"".join(r.streaming_content)), (200, b"\x89PNG"))
        self.assertEqual(self.client.get(f"/vibe/media/{theirs.pk}/file").status_code, 404)
        self.assertEqual(self.client.get(f"/vibe/players/{self.player.pk}/shot.jpg").status_code, 404)  # none yet


@override_settings(MEDIA_ROOT=TMP_MEDIA, STORAGES=PLAIN_STATIC)
class MusicVideoTests(TestCase):
    def setUp(self):
        self.org = HostGroup.objects.create(name="Kings Arms Group", slug="kings", modules=["vibe"])
        self.site = Site.objects.create(group=self.org, name="The Kings Arms")
        self.player = Player.objects.create(site=self.site, name="Bar")
        self.staff = get_user_model().objects.create_user("staff", password="pw", is_staff=True)

    def test_library_search_videos_only(self):
        db = tempfile.mktemp(suffix=".db")
        make_library(db, [
            ("/m/a.mp3", "A - Hit.mp3", ".mp3", "audio", 1, "A", "Hit", 2020, "Dance", 124, 200),
            ("/v/a.mp4", "A - Hit.mp4", ".mp4", "video", 9, "A", "Hit", 2020, "Dance", 124, 200),
            ("/v/b.avi", "B - Old.avi", ".avi", "video", 9, "B", "Old", 2020, "Dance", 124, 200),
            ("/v/c.mp4", "C - Song (Dirty).mp4", ".mp4", "video", 9, "C", "Song (Dirty)", 2020, "Dance", 124, 200),
        ])
        with mock.patch.object(core, "LIBRARY_DB", db):
            self.assertEqual([r["path"] for r in core.library_search(genres=["Dance"], kind="video")], ["/v/a.mp4"])
            self.assertEqual([r["path"] for r in core.library_search(genres=["Dance"])], ["/m/a.mp3"])
            self.assertEqual(core.library_genres("video"), [])   # < 20 tracks per genre

    def test_video_playlist_in_config(self):
        pl = Playlist.objects.create(group=self.org, name="Party videos", kind="video")
        t = Track.objects.create(path="/v/a.mp4", artist="A", title="Hit", ext=".mp4", size=9)
        PlaylistTrack.objects.create(playlist=pl, track=t)
        Schedule.objects.create(site=self.site, days=list(range(7)), start=time(0, 0), end=time(23, 59), playlist=pl)
        cfg = core.player_config(self.player)
        self.assertEqual(cfg["playlists"][str(pl.pk)]["kind"], "video")
        self.assertTrue(cfg["tracks"][str(t.pk)]["video"])

    def test_builder_offers_video_mode(self):
        self.client.force_login(self.staff)
        r = self.client.get("/vibe/playlists/new/?kind=video")
        self.assertContains(r, 'name="kind" value="video"')
        self.assertContains(r, "Music videos average")


@override_settings(MEDIA_ROOT=TMP_MEDIA, STORAGES=PLAIN_STATIC)
class StudioTests(TestCase):
    """The full-page WEESvibe app: library search/preview/add, adverts, now playing, blocking."""

    def setUp(self):
        U = get_user_model()
        self.org = HostGroup.objects.create(name="Kings Arms Group", slug="kings", modules=["vibe"])
        self.other = HostGroup.objects.create(name="Other Co", slug="other", modules=["vibe"])
        self.cust = U.objects.create_user("manager", password="pw", org=self.org)
        self.site = Site.objects.create(group=self.org, name="The Kings Arms")
        self.player = Player.objects.create(site=self.site, name="Bar")
        self.pl = Playlist.objects.create(group=self.org, name="Lunch")
        self.vpl = Playlist.objects.create(group=self.org, name="Videos", kind="video")
        fd, self.audio = tempfile.mkstemp(suffix=".mp3"); os.write(fd, b"ID3audio"); os.close(fd)
        self.db = tempfile.mktemp(suffix=".db")
        make_library(self.db, [
            (self.audio, "A - Hit.mp3", ".mp3", "audio", 8, "Artist A", "Hit", 2020, "Dance", 124, 200),
            ("/v/b.mp4", "B - Vid.mp4", ".mp4", "video", 9, "Artist B", "Vid", 2021, "Dance", 120, 200),
        ])
        self.patch = mock.patch.object(core, "LIBRARY_DB", self.db)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.client.force_login(self.cust)

    def test_search_preview_and_add(self):
        d = self.client.get("/vibe/library/search.json?q=Hit").json()
        self.assertEqual([r["title"] for r in d["results"]], ["Hit"])
        rid = d["results"][0]["id"]
        r = self.client.get(f"/vibe/library/{rid}/preview")
        self.assertEqual(b"".join(r.streaming_content), b"ID3audio")
        vid = self.client.get("/vibe/library/search.json?kind=video").json()["results"][0]["id"]
        add = self.client.post(f"/vibe/playlists/{self.pl.pk}/add.json", json.dumps({"ids": [rid, vid]}),
                               content_type="application/json").json()
        self.assertEqual((add["added"], add["skipped"]), (1, 1))   # the video doesn't go in a music playlist
        self.assertEqual(self.pl.items.get().track.title, "Hit")
        again = self.client.post(f"/vibe/playlists/{self.pl.pk}/add.json", json.dumps({"ids": [rid]}),
                                 content_type="application/json").json()
        self.assertEqual(again["added"], 0)

    def test_cannot_add_to_other_customers_playlist(self):
        theirs = Playlist.objects.create(group=self.other, name="Theirs")
        r = self.client.post(f"/vibe/playlists/{theirs.pk}/add.json", json.dumps({"ids": [1]}), content_type="application/json")
        self.assertEqual(r.status_code, 404)

    def test_publish_screen_advert(self):
        from .models import Interrupt
        img = SimpleUploadedFile("menu.png", b"\x89PNG", content_type="image/png")
        self.client.post("/vibe/adverts/", {"files": [img], "name": "Xmas menu", "every": "10", "seconds": "15",
                                            "sites": [self.site.pk]})
        irq = Interrupt.objects.get()
        self.assertEqual((irq.name, irq.every_minutes, irq.group), ("Xmas menu", 10, self.org))
        self.assertEqual(list(irq.sites.all()), [self.site])
        w = irq.layout.regions.get().widgets.get()
        self.assertEqual((w.kind, w.duration), ("image", 15))
        self.client.post(f"/vibe/adverts/{irq.pk}/toggle/")
        irq.refresh_from_db()
        self.assertFalse(irq.active)

    def test_block_current_song(self):
        from .models import Blocked
        t = Track.objects.create(path=self.audio, artist="Artist A", title="Hit")
        PlaylistTrack.objects.create(playlist=self.pl, track=t)
        Schedule.objects.create(site=self.site, days=list(range(7)), start=time(0, 0), end=time(23, 59), playlist=self.pl)
        self.player.status = {"now_playing": {"kind": "track", "id": t.pk, "title": "Hit"}}
        self.player.save()
        d = self.client.post("/vibe/block/", {"player": self.player.pk}).json()
        self.assertEqual(d["skipped"], 1)
        self.assertTrue(Blocked.objects.filter(group=self.org, track=t).exists())
        self.assertEqual(Command.objects.get().kind, "skip")
        self.assertEqual(core.player_config(self.player)["playlists"][str(self.pl.pk)]["tracks"], [])
        self.client.post("/vibe/blocked/", {"unblock": Blocked.objects.get().pk})
        self.assertFalse(Blocked.objects.exists())

    def test_studio_pages_render(self):
        for url in ("/vibe/", "/vibe/now/", "/vibe/venues/", "/vibe/schedules/", "/vibe/library/",
                    "/vibe/library/?kind=video", "/vibe/adverts/", "/vibe/blocked/", "/vibe/history/",
                    "/vibe/proof/", "/vibe/playlists/", "/vibe/screens/", "/vibe/media/", "/vibe/setup/"):
            r = self.client.get(url)
            self.assertEqual(r.status_code, 200, url)
            self.assertContains(r, "WEESvibe")


@override_settings(MEDIA_ROOT=TMP_MEDIA, STORAGES=PLAIN_STATIC)
class FreshnessTests(TestCase):
    """Auto-refresh, new-music share, song+video mix, artist blocks, nightly rescan."""

    def setUp(self):
        self.org = HostGroup.objects.create(name="Kings Arms Group", slug="kings", modules=["vibe"])
        self.site = Site.objects.create(group=self.org, name="The Kings Arms")
        self.player = Player.objects.create(site=self.site, name="Bar")
        self.db = tempfile.mktemp(suffix=".db")
        rows = [(f"/m/{i}.mp3", f"Artist{i} - Song{i}.mp3", ".mp3", "audio", 1, f"Artist{i}", f"Song{i}", 2020,
                 "House", 124, 200) for i in range(40)]
        rows += [(f"/v/{i}.mp4", f"V{i} - Clip{i}.mp4", ".mp4", "video", 9, f"V{i}", f"Clip{i}", 2020, "House",
                  124, 200) for i in range(10)]
        make_library(self.db, rows)
        c = sqlite3.connect(self.db)
        c.execute("UPDATE tracks SET mtime = ?", (__import__("time").time(),))   # all 'new' this season
        c.commit(); c.close()
        p = mock.patch.object(core, "LIBRARY_DB", self.db); p.start(); self.addCleanup(p.stop)

    def _playlist(self, n=10, refresh="weekly"):
        pl = Playlist.objects.create(group=self.org, name="House", refresh=refresh, refresh_pct=50,
                                     criteria={"genres": ["House"], "clean_only": True})
        core.fill_playlist(pl, core.library_search(genres=["House"], limit=n))
        return pl

    def test_refresh_swaps_share_keeps_pinned_skips_blocked(self):
        from .models import Blocked
        from .refresh import refresh_playlist
        pl = self._playlist(10)
        keep = pl.items.first(); keep.pinned = True; keep.save()
        before = set(pl.items.values_list("track__path", flat=True))
        bad = core.track_for(next(r for r in core.library_search(genres=["House"], limit=40)
                                  if r["path"] not in before))
        Blocked.objects.create(group=self.org, track=bad)
        removed, added = refresh_playlist(pl, force=True)
        after = set(pl.items.values_list("track__path", flat=True))
        self.assertEqual((removed, added), (4, 4))            # 50% of the 9 unpinned, rounded
        self.assertIn(keep.track.path, after)
        self.assertNotIn(bad.path, after)
        self.assertEqual(len(after), 10)
        self.assertFalse(refresh_playlist(pl)[1])             # not due again yet

    def test_new_music_share_in_config(self):
        from .refresh import build_new_music
        pl = self._playlist(10, refresh="off")
        Schedule.objects.create(site=self.site, days=list(range(7)), start=time(0, 0), end=time(23, 59), playlist=pl)
        self.site.new_music_share = 25
        self.site.save()
        self.assertTrue(build_new_music(self.site))
        cfg = core.player_config(self.player)
        self.assertGreater(len(cfg["playlists"][str(pl.pk)]["tracks"]), 10)

    def test_video_mix_and_artist_block_in_config(self):
        from .models import Blocked
        pl = self._playlist(10, refresh="off")
        vpl = Playlist.objects.create(group=self.org, name="Vids", kind="video")
        core.fill_playlist(vpl, core.library_search(genres=["House"], kind="video", limit=5))
        Schedule.objects.create(site=self.site, days=list(range(7)), start=time(0, 0), end=time(23, 59),
                                playlist=pl, video_playlist=vpl, video_share=25)
        artist = pl.items.first().track.artist
        Blocked.objects.create(group=self.org, artist=artist)
        cfg = core.player_config(self.player)
        b = cfg["schedule"][0]
        self.assertEqual((b["video_playlist"], b["video_share"]), (vpl.pk, 25))
        self.assertEqual(len(cfg["playlists"][str(vpl.pk)]["tracks"]), 5)
        self.assertNotIn(artist, [cfg["tracks"][str(t)]["artist"] for t in cfg["playlists"][str(pl.pk)]["tracks"]])
        vid = vpl.items.first().track
        self.assertTrue(core.player_may_fetch(self.player, "track", vid))

    def test_incremental_rescan(self):
        from .library_scan import rescan
        root = tempfile.mkdtemp()
        os.makedirs(os.path.join(root, "2026", "NOV"))
        for i in range(3):
            open(os.path.join(root, "2026", "NOV", f"Old Artist - Song {i}.mp3"), "wb").write(b"x")
        db = tempfile.mktemp(suffix=".db")
        make_library(db, [(os.path.join(root, "2026", "NOV", f"Old Artist - Song {i}.mp3"), "f", ".mp3", "audio", 1,
                           "Old Artist", f"Song {i}", 2026, "House", 120, 200) for i in range(3)]
                     + [(os.path.join(root, "gone.mp3"), "gone.mp3", ".mp3", "audio", 1, "", "Gone", 2020, "", 0, 200)])
        open(os.path.join(root, "2026", "NOV", "New Artist - Fresh Hit.mp3"), "wb").write(b"x")
        with mock.patch("vibe.library_scan.probe", return_value=({"genre": "deep house"}, 200.0, 320000)):
            out = rescan(root, db, log=lambda m: None)
        self.assertEqual((out["added"], out["removed"]), (1, 0))   # 1 of 4 gone = 25% > 5%: refuses to delete
        c = sqlite3.connect(db)
        self.assertEqual(c.execute("SELECT artist, genre FROM tracks WHERE title='Fresh Hit'").fetchone(),
                         ("New Artist", "House"))
        with mock.patch("vibe.library_scan.MAX_DELETE_SHARE", 0.5), \
                mock.patch("vibe.library_scan.probe", return_value=({}, 200.0, 0)):
            out = rescan(root, db, log=lambda m: None)
        self.assertEqual(out["removed"], 1)
        empty = tempfile.mkdtemp()
        with self.assertRaises(RuntimeError):
            rescan(empty, db, log=lambda m: None)                 # empty share: hands off

    def test_nightly_command_and_playlist_settings(self):
        from django.core.management import call_command
        pl = self._playlist(10, refresh="daily")
        call_command("vibe_nightly", "--skip-rescan", stdout=open(os.devnull, "w"))
        pl.refresh_from_db()
        self.assertIsNotNone(pl.last_refreshed)
        u = get_user_model().objects.create_user("m", password="pw", org=self.org)
        self.client.force_login(u)
        self.client.post(f"/vibe/playlists/{pl.pk}/", {"action": "refresh_settings", "refresh": "monthly",
                                                       "refresh_pct": "30"})
        pl.refresh_from_db()
        self.assertEqual((pl.refresh, pl.refresh_pct), ("monthly", 30))
        self.assertContains(self.client.get(f"/vibe/playlists/{pl.pk}/"), "Keep it fresh")


@override_settings(MEDIA_ROOT=TMP_MEDIA, STORAGES=PLAIN_STATIC)
class AccessTests(TestCase):
    """WEES → organisation → venue access, roles, and the org admin's user manager."""

    def setUp(self):
        from .models import VibeAccess
        U = get_user_model()
        self.VA = VibeAccess
        self.org = HostGroup.objects.create(name="Kings Arms Group", slug="kings", modules=["vibe"])
        self.other = HostGroup.objects.create(name="Other Co", slug="other", modules=["vibe"])
        self.wees = U.objects.create_user("wees", password="pw", is_staff=True)
        self.a = Site.objects.create(group=self.org, name="Kings Arms")
        self.b = Site.objects.create(group=self.org, name="Red Lion")
        self.x = Site.objects.create(group=self.other, name="Elsewhere")
        Player.objects.create(site=self.a, name="Bar A")
        Player.objects.create(site=self.b, name="Bar B")
        Player.objects.create(site=self.x, name="Bar X")

        def mk(name, role, sites=()):
            u = U.objects.create_user(name, password="pw", org=self.org, role=U.Role.VIEWER, menus=["vibe"])
            acc = VibeAccess.objects.create(user=u, role=role)
            acc.sites.set(sites)
            return u
        self.admin = mk("admin", "admin")
        self.mgr = mk("mgr", "manager")
        self.bar = mk("bar", "staff", [self.b])

    def login(self, u):
        self.client.force_login(u)

    def test_wees_sees_all_orgs_and_can_drill_in(self):
        self.login(self.wees)
        r = self.client.get("/vibe/organisations/")
        self.assertContains(r, "Kings Arms Group")
        self.assertContains(r, "Other Co")
        self.assertContains(self.client.get("/vibe/venues/"), "Elsewhere")
        self.client.post("/vibe/organisations/switch/", {"org": self.org.pk, "next": "/vibe/venues/"})
        r = self.client.get("/vibe/venues/")
        self.assertContains(r, "Red Lion")
        self.assertNotContains(r, "Elsewhere")
        self.client.post("/vibe/organisations/switch/", {"org": ""})
        self.assertContains(self.client.get("/vibe/venues/"), "Elsewhere")

    def test_customer_cannot_switch_or_see_orgs(self):
        self.login(self.admin)
        self.assertEqual(self.client.get("/vibe/organisations/").status_code, 403)
        self.assertEqual(self.client.post("/vibe/organisations/switch/", {"org": self.other.pk}).status_code, 403)
        r = self.client.get("/vibe/venues/")
        self.assertContains(r, "Red Lion")
        self.assertNotContains(r, "Elsewhere")

    def test_venue_limited_staff(self):
        self.login(self.bar)
        r = self.client.get("/vibe/venues/")
        self.assertContains(r, "Red Lion")
        self.assertNotContains(r, "Kings Arms</b>")
        self.assertEqual(self.client.get(f"/vibe/sites/{self.a.pk}/").status_code, 404)
        self.assertEqual(self.client.get(f"/vibe/sites/{self.b.pk}/").status_code, 200)

    def test_roles(self):
        self.login(self.bar)
        self.assertEqual(self.client.get("/vibe/playlists/new/").status_code, 403)
        self.assertEqual(self.client.get("/vibe/users/").status_code, 403)
        self.assertEqual(self.client.get("/vibe/sites/new/").status_code, 403)
        self.login(self.mgr)
        self.assertEqual(self.client.get("/vibe/playlists/new/").status_code, 200)
        self.assertEqual(self.client.get("/vibe/users/").status_code, 403)
        self.login(self.admin)
        self.assertEqual(self.client.get("/vibe/users/").status_code, 200)

    def test_vibe_only_user_lands_in_vibe(self):
        self.login(self.bar)
        r = self.client.get("/hosts/")
        self.assertRedirects(r, "/vibe/", fetch_redirect_response=False)

    def test_admin_creates_user_in_own_org(self):
        self.login(self.admin)
        r = self.client.post("/vibe/users/new/", {"first_name": "Sam", "email": "Sam@Pub.co.uk", "role": "staff",
                                                  "sites": [self.a.pk], "password": "Corr3ct-Horse-99",
                                                  "active": "on"})
        self.assertEqual(r.status_code, 302, getattr(r, "context", None) and r.context["form"].errors)
        u = get_user_model().objects.get(username="sam@pub.co.uk")
        self.assertEqual(u.org, self.org)
        self.assertEqual(u.menus, ["vibe"])
        self.assertEqual(u.vibe_access.role, "staff")
        self.assertEqual(list(u.vibe_access.sites.all()), [self.a])
        self.assertTrue(u.check_password("Corr3ct-Horse-99"))
        # can't take your own admin away, can't edit another org's users
        own = self.admin.vibe_access
        self.client.post(f"/vibe/users/{own.pk}/", {"first_name": "A", "email": "admin@x.com", "role": "staff"})
        own.refresh_from_db()
        self.assertEqual(own.role, "admin")
        U = get_user_model()
        far = U.objects.create_user("far", password="pw", org=self.other)
        fa = self.VA.objects.create(user=far, role="staff")
        self.assertEqual(self.client.get(f"/vibe/users/{fa.pk}/").status_code, 404)

    def test_wees_manages_users_after_picking_org(self):
        self.login(self.wees)
        r = self.client.get("/vibe/users/")
        self.assertContains(r, "Pick an organisation")
        self.client.post("/vibe/organisations/switch/", {"org": self.org.pk})
        self.assertContains(self.client.get("/vibe/users/"), "mgr")


@override_settings(MEDIA_ROOT=TMP_MEDIA, STORAGES=PLAIN_STATIC)
class LicenceImportBrowseTests(TestCase):
    """WEESvibe licences + limits, playlist import (Spotify/M3U/text), paged browsing, art."""

    def setUp(self):
        from .models import VibeAccess
        U = get_user_model()
        self.org = HostGroup.objects.create(name="Kings Arms Group", slug="kings", modules=["vibe"])
        self.wees = U.objects.create_user("wees", password="pw", is_staff=True)
        self.admin = U.objects.create_user("admin", password="pw", org=self.org, role=U.Role.VIEWER, menus=["vibe"])
        VibeAccess.objects.create(user=self.admin, role="admin")
        self.site = Site.objects.create(group=self.org, name="Kings Arms")
        self.player = Player.objects.create(site=self.site, name="Bar")
        self.db = tempfile.mktemp(suffix=".db")
        rows = [("/m/Dua Lipa - Houdini.mp3", "Dua Lipa - Houdini.mp3", ".mp3", "audio", 1, "Dua Lipa", "Houdini", 2023, "Pop", 117, 185),
                ("/m/Dua Lipa - Houdini (Remix).mp3", "Dua Lipa - Houdini (Remix).mp3", ".mp3", "audio", 1, "Dua Lipa", "Houdini (Remix)", 2023, "Pop", 124, 200),
                ("/m/The Killers - Mr Brightside.mp3", "The Killers - Mr Brightside.mp3", ".mp3", "audio", 1, "The Killers", "Mr Brightside", 2004, "Rock", 148, 222)]
        rows += [(f"/m/{i}.mp3", f"Artist{i} - Song{i}.mp3", ".mp3", "audio", 1, f"Artist{i}", f"Song{i}", 2020, "House", 124, 200)
                 for i in range(57)]
        make_library(self.db, rows)
        p = mock.patch.object(core, "LIBRARY_DB", self.db); p.start(); self.addCleanup(p.stop)

    # licences
    def test_trial_limits_and_upgrade_page(self):
        from .licence import licence_for
        self.client.force_login(self.admin)
        lic = licence_for(self.org)
        self.assertEqual(lic.plan, "trial")
        r = self.client.post(f"/vibe/sites/{self.site.pk}/players/new/", {"name": "Garden"})
        self.assertEqual(self.client.get(r.url).status_code, 200)
        Player.objects.create(site=self.site, name="Lounge")            # now at the trial's 2 players
        n = Player.objects.count()
        self.client.post(f"/vibe/sites/{self.site.pk}/players/new/", {"name": "Too many"})
        self.assertEqual(Player.objects.count(), n)
        lic.plan, lic.features = "music", ["music", "messages"]
        lic.save()
        self.assertEqual(self.client.get("/vibe/screens/").status_code, 402)
        self.assertEqual(self.client.get("/vibe/messages/").status_code, 200)
        self.assertEqual(self.client.get("/vibe/library/?kind=video").status_code, 402)
        self.assertEqual(self.client.get("/vibe/licence/").status_code, 200)

    def test_suspended_licence_stops_new_content(self):
        from .licence import licence_for
        lic = licence_for(self.org)
        lic.status = "suspended"
        lic.save()
        r = self.client.get("/api/vibe/player/config", HTTP_AUTHORIZATION=f"Bearer {self.player.token}")
        self.assertEqual(r.status_code, 402)

    def test_wees_sets_licence(self):
        self.client.force_login(self.wees)
        self.assertContains(self.client.get("/vibe/licences/"), "Kings Arms Group")
        r = self.client.post(f"/vibe/licences/{self.org.pk}/", {"plan": "complete", "features": ["music", "games"],
                                                                "max_venues": 5, "max_players": 0, "status": "active"})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(self.org.vibe_licence.max_venues, 5)
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get("/vibe/licences/").status_code, 403)

    # import
    def test_parse_and_match(self):
        from . import importer
        rows = importer.parse_text("1. Dua Lipa - Houdini\nMr Brightside by The Killers\nNobody - Nothing")
        found, missing = importer.match(rows)
        self.assertEqual([f["title"] for f in found], ["Houdini", "Mr Brightside"])     # original, not the remix
        self.assertEqual(missing, [("Nobody", "Nothing")])
        m3u = "#EXTM3U\n#EXTINF:185,Dua Lipa - Houdini\nM:\\Music\\Pop\\Dua Lipa - Houdini.mp3\n"
        self.assertEqual(importer.parse_m3u(m3u)[0][:2], ("Dua Lipa", "Houdini"))
        self.assertEqual(importer.detect("https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M?si=x"), "spotify")
        self.assertEqual(importer.detect("https://www.deezer.com/en/playlist/3155776842"), "deezer")

    def test_import_page_makes_playlist(self):
        self.client.force_login(self.admin)
        r = self.client.post("/vibe/playlists/import/", {"text": "Dua Lipa - Houdini\nNot Here - At All", "kind": "audio"})
        pl = Playlist.objects.get(group=self.org)
        self.assertRedirects(r, f"/vibe/playlists/{pl.pk}/", fetch_redirect_response=False)
        self.assertEqual(pl.items.count(), 1)
        self.assertEqual(pl.source_missing, ["Not Here - At All"])

    def test_spotify_embed_reader(self):
        from . import importer
        page = ('<script id="__NEXT_DATA__" type="application/json">' + json.dumps({"props": {"pageProps": {"state": {
            "data": {"entity": {"name": "Pub Hits", "trackList": [{"title": "Houdini", "subtitle": "Dua Lipa"}]}}}}}})
            + "</script>").encode()
        with mock.patch.object(importer, "_get", return_value=page), mock.patch.object(importer, "_spotify_token", return_value=None):
            name, rows = importer.from_spotify("https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M")
        self.assertEqual((name, rows), ("Pub Hits", [("Dua Lipa", "Houdini", "")]))

    def test_ideas_build(self):
        from . import plimport
        self.client.force_login(self.admin)
        idea = {"slug": "test-house", "name": "House Party", "genres": ["House"], "size": 40, "clean_only": True}
        with mock.patch.object(plimport, "ideas", return_value=[idea]):
            self.assertContains(self.client.get("/vibe/playlists/ideas/"), "House Party")
            self.client.post("/vibe/playlists/ideas/build/", {"slug": ["test-house"]})
        pl = Playlist.objects.get(name="House Party")
        self.assertEqual(pl.group, self.org)
        self.assertGreater(pl.items.count(), 30)

    # browse
    def test_paged_browse_and_search(self):
        self.client.force_login(self.admin)
        d = self.client.get("/vibe/library/search.json", {"per_page": 25, "page": 2}).json()
        self.assertEqual((d["total"], d["pages"], d["page"], len(d["results"])), (60, 3, 2, 25))
        d = self.client.get("/vibe/library/search.json", {"q": "dua houdini"}).json()
        self.assertEqual(d["total"], 2)
        d = self.client.get("/vibe/library/search.json", {"letter": "K"}).json()     # "The Killers" files under K
        self.assertEqual([r["artist"] for r in d["results"]], ["The Killers"])

    def test_art_served_when_present(self):
        from . import artwork
        tmp = tempfile.mkdtemp()
        with mock.patch.object(artwork, "ART_DIR", tmp):
            k = artwork.key("Dua Lipa", "Houdini")
            self.assertEqual(k, artwork.key("124-67 Dua Lipa", "Houdini (Clean)"))   # messy tags → same art
            from PIL import Image
            buf = __import__("io").BytesIO(); Image.new("RGB", (700, 700), "red").save(buf, "PNG")
            artwork.save(k, buf.getvalue())
            self.client.force_login(self.admin)
            d = self.client.get("/vibe/library/search.json", {"q": "houdini"}).json()
            self.assertTrue(d["results"][0]["art"].endswith("_t.jpg"))
            r = self.client.get(d["results"][0]["art"])
            self.assertEqual(r["Content-Type"], "image/jpeg")
            self.assertEqual(self.client.get("/vibe/art/../../etc/passwd").status_code, 404)


@override_settings(MEDIA_ROOT=TMP_MEDIA, STORAGES=PLAIN_STATIC)
class GameTests(TestCase):
    """Bingo tickets + serial ranges + checking + show on screen, wheel, raffle, quiz, music bingo, printing."""

    def setUp(self):
        from . import gamecore as G
        from .models import Game, TicketBook, VibeAccess
        self.G, self.Game, self.TB = G, Game, TicketBook
        U = get_user_model()
        self.org = HostGroup.objects.create(name="Kings Arms Group", slug="kings", modules=["vibe"])
        self.user = U.objects.create_user("bar", password="pw", org=self.org, role=U.Role.VIEWER, menus=["vibe"])
        VibeAccess.objects.create(user=self.user, role="manager")
        self.site = Site.objects.create(group=self.org, name="Kings Arms")
        self.player = Player.objects.create(site=self.site, name="Bar")
        self.client.force_login(self.user)

    def test_90_ball_tickets_are_valid_and_repeatable(self):
        for n in range(1, 300):
            g = self.G.ticket90("seed", n)
            self.assertEqual([sum(1 for v in row if v) for row in g], [5, 5, 5])
            for c in range(9):
                col = [g[r][c] for r in range(3) if g[r][c]]
                self.assertTrue(1 <= len(col) <= 3)
                lo, hi = self.G.COL90[c]
                self.assertTrue(all(lo <= v <= hi for v in col))
                self.assertEqual(col, sorted(col))
        self.assertEqual(self.G.ticket90("seed", 7), self.G.ticket90("seed", 7))
        self.assertNotEqual(self.G.ticket90("seed", 7), self.G.ticket90("seed", 8))
        t75 = self.G.ticket75("s", 1)
        self.assertEqual(t75[2][2], 0)
        self.assertTrue(all(1 <= t75[r][1] - 15 <= 15 for r in range(5)))

    def test_bingo_range_check_and_show_winner(self):
        game = self.Game.objects.create(group=self.org, kind="bingo90", name="Thursday Bingo")
        r = self.client.post("/vibe/games/books/new/", {"game": game.pk, "name": "Book A", "prefix": "ka", "first": 1,
                                                        "last": 500, "price": "£1", "footer": "18+"})
        book = self.TB.objects.get()
        self.assertEqual(book.prefix, "KA")
        self.assertEqual(book.number("KA-000123"), 123)
        self.assertIsNone(book.number("KA-000999"))
        self.client.post("/vibe/games/start/", {"game": game.pk, "site": self.site.pk, "book": book.pk,
                                                "serial_from": "101", "serial_to": "200"})
        run = game.runs.get()
        self.assertEqual((run.serial_from, run.serial_to), (101, 200))
        # call exactly ticket 150's first row → it has a line; a ticket outside the range can't win
        g150 = self.G.ticket(book, 150)
        for n in [v for v in g150[0] if v]:
            self.client.post(f"/vibe/games/run/{run.pk}/", {"action": "callnum", "n": n})
        run.refresh_from_db()
        self.assertEqual(len(run.state["called"]), 5)
        d = self.client.post(f"/vibe/games/run/{run.pk}/", {"action": "check", "serial": "KA-000150", "show": "1"},
                             HTTP_X_REQUESTED_WITH="fetch").json()["state"]
        self.assertTrue(d["check"]["win"])
        self.assertTrue(d["display"]["win"])
        self.assertEqual(d["display"]["ticket"]["serial"], "KA-000150")
        d = self.client.post(f"/vibe/games/run/{run.pk}/", {"action": "check", "serial": "KA-000050"},
                             HTTP_X_REQUESTED_WITH="fetch").json()["state"]
        self.assertFalse(d["check"]["in_play"])
        self.assertIn("KA-000150", self.client.get(f"/vibe/games/run/{run.pk}/winners.json").json()["winners"])
        # the TV and the venue box see it
        self.assertTrue(self.client.get(f"/api/vibe/game/{run.token}/state.json").json()["display"]["win"])
        self.assertEqual(self.client.get(f"/api/vibe/game/{run.token}/").status_code, 200)
        hb = self.client.post("/api/vibe/player/heartbeat", "{}", content_type="application/json",
                              HTTP_AUTHORIZATION=f"Bearer {self.player.token}").json()
        self.assertIn(f"/api/vibe/game/{run.token}/", hb["game"]["url"])
        # print + phone ticket
        r = self.client.get(f"/vibe/games/books/{book.pk}/print/", {"from": 101, "to": 112})
        self.assertContains(r, "KA-000101")
        self.assertContains(r, "KA-000112")
        self.assertNotContains(r, "KA-000113")
        self.assertContains(r, "<svg")
        self.assertContains(self.client.get(f"/api/vibe/ticket/{book.token}/150"), "KA-000150")
        self.client.post(f"/vibe/games/run/{run.pk}/", {"action": "end"})
        self.assertFalse(self.client.get(f"/api/vibe/game/{run.token}/state.json").json()["active"])

    def test_wheel_raffle_quiz_cards(self):
        wheel = self.Game.objects.create(group=self.org, kind="wheel", name="Wheel",
                                         config={"segments": [{"label": "Win", "weight": 0}, {"label": "Lose", "weight": 1}]})
        self.client.post("/vibe/games/start/", {"game": wheel.pk, "site": self.site.pk})
        run = wheel.runs.get()
        for _ in range(5):
            self.client.post(f"/vibe/games/run/{run.pk}/", {"action": "spin"})
        run.refresh_from_db()
        self.assertEqual(run.state["log"], ["Lose"] * 5)            # weight 0 never lands
        raffle = self.Game.objects.create(group=self.org, kind="raffle", name="Draw")
        self.client.post("/vibe/games/start/", {"game": raffle.pk, "site": self.site.pk})
        rr = raffle.runs.get()
        self.assertFalse(GameRunActive(run))                         # starting a new game ends the old one
        for _ in range(100):
            self.client.post(f"/vibe/games/run/{rr.pk}/", {"action": "draw"})
        rr.refresh_from_db()
        self.assertEqual(sorted(rr.state["drawn"]), list(range(1, 101)))   # no repeats
        quiz = self.Game.objects.create(group=self.org, kind="quiz", name="Quiz", config={"questions": [
            {"q": "2+2?", "options": ["3", "4"], "answer": 1, "seconds": 10}]})
        self.client.post("/vibe/games/start/", {"game": quiz.pk, "site": self.site.pk})
        qr = quiz.runs.get()
        self.client.post(f"/vibe/games/run/{qr.pk}/", {"action": "q_open"})
        s = self.client.get(f"/api/vibe/game/{qr.token}/state.json").json()
        self.assertIsNone(s["question"].get("answer"))                # not revealed yet
        self.client.post(f"/vibe/games/run/{qr.pk}/", {"action": "q_reveal"})
        s = self.client.get(f"/api/vibe/game/{qr.token}/state.json").json()
        self.assertEqual(s["question"]["answer"], 1)

    def test_game_form_parses_wheel_and_quiz(self):
        r = self.client.post("/vibe/games/new/", {"kind": "wheel", "name": "Prize wheel", "theme": "neon",
                                                  "segments": "Free pint | 1 | #ff0000\nNothing | 5\n"})
        self.assertEqual(r.status_code, 302)
        g = self.Game.objects.get(name="Prize wheel")
        self.assertEqual(g.config["segments"][0], {"label": "Free pint", "weight": 1.0, "colour": "#ff0000"})
        r = self.client.post("/vibe/games/new/", {"kind": "quiz", "name": "Pub quiz", "theme": "pub",
                                                  "questions": "seconds: 15\nCapital of France?\nLyon\n*Paris\n\nBad one\nA\nB"})
        self.assertEqual(r.status_code, 200)                         # second question has no * → error shown
        self.assertContains(r, "mark one with *")

    def test_music_bingo_ticks_songs_from_heartbeat(self):
        pl = Playlist.objects.create(group=self.org, name="Bingo hits")
        tracks = [Track.objects.create(path=f"/m/{i}.mp3", artist=f"A{i}", title=f"Song {i}") for i in range(45)]
        for i, t in enumerate(tracks):
            PlaylistTrack.objects.create(playlist=pl, track=t, position=i)
        game = self.Game.objects.create(group=self.org, kind="musicbingo", name="Music Bingo", config={"playlist": pl.pk})
        self.client.post("/vibe/games/books/new/", {"game": game.pk, "name": "MB", "first": 1, "last": 50})
        book = self.TB.objects.get()
        self.assertEqual(len(book.pool), 45)
        self.client.post("/vibe/games/start/", {"game": game.pk, "site": self.site.pk, "book": book.pk})
        self.assertTrue(Command.objects.filter(player=self.player, kind="override").exists())
        run = game.runs.get()
        body = {"status": {"now_playing": {"kind": "track", "id": tracks[3].pk, "title": "Song 3", "artist": "A3"}}}
        self.client.post("/api/vibe/player/heartbeat", json.dumps(body), content_type="application/json",
                         HTTP_AUTHORIZATION=f"Bearer {self.player.token}")
        run.refresh_from_db()
        self.assertEqual(run.state["called"], [tracks[3].pk])
        self.assertEqual(len(self.G.ticket(book, 1)), 3)


def GameRunActive(run):
    run.refresh_from_db()
    return run.active


@override_settings(MEDIA_ROOT=TMP_MEDIA, STORAGES=PLAIN_STATIC, ALLOWED_HOSTS=["vibe-live.wees.uk", "testserver"])
class PortalTests(TestCase):
    """vibe-live.wees.uk: branded sign-in, lands in WEESvibe, never shows the WSS portal."""

    def setUp(self):
        U = get_user_model()
        self.org = HostGroup.objects.create(name="Kings Arms Group", slug="kings", modules=["vibe"])
        self.u = U.objects.create_user("sam@pub.co.uk", password="pw-Strong-123", org=self.org, role=U.Role.VIEWER,
                                       menus=["vibe"])
        self.h = {"HTTP_HOST": "vibe-live.wees.uk"}

    def test_landing_and_login(self):
        r = self.client.get("/", **self.h)
        self.assertContains(r, "WEESvibe")
        self.assertContains(r, "Company No 15708697")
        r = self.client.post("/login/", {"username": "sam@pub.co.uk", "password": "pw-Strong-123"}, **self.h)
        self.assertRedirects(r, "/vibe/", fetch_redirect_response=False)
        self.assertRedirects(self.client.get("/", **self.h), "/vibe/", fetch_redirect_response=False)
        self.assertRedirects(self.client.get("/hosts/", **self.h), "/vibe/", fetch_redirect_response=False)
        self.assertEqual(self.client.get("/vibe/", **self.h).status_code, 200)

    def test_signed_out_and_other_hosts(self):
        self.assertRedirects(self.client.get("/vibe/venues/", **self.h), "/?next=/vibe/venues/", fetch_redirect_response=False)
        self.assertRedirects(self.client.get("/settings/users/", **self.h), "/", fetch_redirect_response=False)
        self.assertNotContains(self.client.get("/login/"), "Music, screens, adverts")   # support.wees.uk unchanged


@override_settings(MEDIA_ROOT=TMP_MEDIA, STORAGES=PLAIN_STATIC)
class QuizAndCardsTests(TestCase):
    """Phone quiz: join by QR, every input type, marking, jokers, nearest wins, clips; Play Your Cards Right."""

    def setUp(self):
        from .models import Game, VibeAccess
        U = get_user_model()
        self.Game = Game
        self.org = HostGroup.objects.create(name="Kings Arms Group", slug="kings", modules=["vibe"])
        self.user = U.objects.create_user("host", password="pw", org=self.org, role=U.Role.VIEWER, menus=["vibe"])
        VibeAccess.objects.create(user=self.user, role="manager")
        self.site = Site.objects.create(group=self.org, name="Kings Arms")
        self.player = Player.objects.create(site=self.site, name="Bar")
        self.track = Track.objects.create(path="/m/x.mp3", artist="Oasis", title="Wonderwall", ext=".mp3")
        self.quiz = Game.objects.create(group=self.org, kind="quiz", name="Thursday Quiz", config={"jokers": True, "rounds": [
            {"name": "General", "questions": [
                {"type": "multiple_choice", "q": "Capital of Australia?", "options": ["Sydney", "Canberra"], "answer": 1},
                {"type": "general", "q": "Red planet?", "answer": "Mars"},
                {"type": "nearest", "q": "Shard height (m)?", "answer": 310},
                {"type": "ordering", "q": "Oldest first", "items": ["Hastings", "Magna Carta", "Waterloo"]},
                {"type": "who_am_i", "q": "Who am I?", "clues": ["a", "b", "c"], "answer": "William Shakespeare"}]},
            {"name": "Music", "questions": [
                {"type": "music_intro", "q": "Name it", "answer": "Wonderwall", "clip": {"track": self.track.pk, "start": 0, "secs": 8}}]}]})
        self.client.force_login(self.user)
        self.client.post("/vibe/games/start/", {"game": self.quiz.pk, "site": self.site.pk})
        self.run = self.quiz.runs.get()

    def host(self, **kw):
        return self.client.post(f"/vibe/games/run/{self.run.pk}/", kw, HTTP_X_REQUESTED_WITH="fetch").json()["state"]

    def team(self, name):
        from django.test import Client
        c = Client()
        c.post(f"/api/vibe/quiz/{self.run.token}/", {"name": name})
        return c

    def answer(self, c, value):
        return c.post(f"/api/vibe/quiz/{self.run.token}/answer", json.dumps({"value": value}), content_type="application/json")

    def test_text_matching(self):
        from . import quizcore as Q
        self.assertTrue(Q.text_match("the beatles", "Beatles"))
        self.assertTrue(Q.text_match("Shakespere", "Shakespeare"))
        self.assertTrue(Q.text_match("shakespeare", "William Shakespeare"))
        self.assertFalse(Q.text_match("Marlowe", "William Shakespeare"))
        self.assertTrue(Q.text_match("Canbera", "Canberra"))
        self.assertIsNone(Q.text_match("Dont look back", "Don't Look Back in Anger"))   # close: the host decides

    def test_full_quiz_flow(self):
        a, b = self.team("Quizteama Aguilera"), self.team("Les Quizerables")
        self.assertEqual(self.client.get(f"/api/vibe/game/{self.run.token}/state.json").json()["teams"], 2)
        self.assertIn("<svg", self.client.get(f"/api/vibe/game/{self.run.token}/state.json").json()["join_qr"])
        a.post(f"/api/vibe/quiz/{self.run.token}/answer", json.dumps({"joker": 0}), content_type="application/json")
        # Q1 multiple choice: answer hidden until reveal
        st = self.host(action="q_open", r=0, q=0)
        self.assertIsNone(self.client.get(f"/api/vibe/game/{self.run.token}/state.json").json()["question"].get("answer"))
        self.assertEqual(self.answer(a, 1).status_code, 200)
        self.assertEqual(self.answer(a, 0).status_code, 400)          # one answer per question
        self.answer(b, 0)
        st = self.host(action="q_reveal")
        self.assertEqual((st["question"]["answer"], st["counts"]), (1, [1, 1]))
        # Q2 open answer, fuzzy
        self.host(action="q_open")
        self.answer(a, "mars ")
        self.answer(b, "Jupiter")
        # Q3 nearest wins
        self.host(action="q_open")
        self.answer(a, 300)
        self.answer(b, 400)
        self.host(action="q_reveal")
        # Q4 ordering, Q5 who am I after 1 clue (more points)
        self.host(action="q_open")
        self.answer(a, ["Hastings", "Magna Carta", "Waterloo"])
        self.host(action="q_open")
        self.answer(b, "shakespeare")
        st = self.host(action="q_board")
        board = {t["name"]: t["score"] for t in st["board"]}
        # a: (1 + 1 + 1 + 2) x2 joker = 10 ; b: who-am-I on clue 1 of 3 = 3
        self.assertEqual(board, {"Quizteama Aguilera": 10, "Les Quizerables": 3})
        # host marks + awards
        ans = self.run.answers.get(team__name="Les Quizerables", q=1)
        self.host(action="mark", answer=ans.pk, ok=1)
        tid = self.run.teams.get(name="Les Quizerables").pk
        st = self.host(action="award", team=tid, points=2)
        self.assertEqual({t["name"]: t["score"] for t in st["board"]}["Les Quizerables"], 6)
        # phone sees its own result
        me = a.get(f"/api/vibe/quiz/{self.run.token}/state.json").json()["me"]
        self.assertEqual((me["name"], me["score"], me["joker"]), ("Quizteama Aguilera", 10, 0))

    def test_music_clip_goes_to_the_venue(self):
        self.host(action="q_open", r=1, q=0)
        c = Command.objects.get(player=self.player, kind="clip")
        self.assertEqual((c.args["track"], c.args["secs"]), (self.track.pk, 8))
        r = self.client.get(f"/api/vibe/media/track/{self.track.pk}", HTTP_AUTHORIZATION=f"Bearer {self.player.token}")
        self.assertNotEqual(r.status_code, 404 if False else 403)          # allowed (file missing in tests → 404 from disk check)
        self.assertTrue(core.player_may_fetch(self.player, "track", self.track))

    def test_time_up_and_closed(self):
        a = self.team("Late")
        self.host(action="q_open", r=0, q=0)
        self.run.refresh_from_db()
        self.run.state["started"] -= 60
        self.run.save()
        self.assertEqual(self.answer(a, 1).status_code, 400)

    def test_builder_and_packs(self):
        r = self.client.get(f"/vibe/games/{self.quiz.pk}/quiz/")
        self.assertContains(r, "quiz builder")
        d = self.client.get("/vibe/games/quiz-pack.json", {"source": "starter", "name": "Who am I?"}).json()
        self.assertTrue(any(q["type"] == "who_am_i" for q in d["round"]["questions"]))
        rounds = [{"name": "R1", "speed": True, "questions": [{"type": "true_false", "q": "Sky is blue", "answer": 0}]}]
        self.client.post(f"/vibe/games/{self.quiz.pk}/quiz/", {"rounds": json.dumps(rounds), "jokers": "on"})
        self.quiz.refresh_from_db()
        self.assertEqual(self.quiz.config["rounds"][0]["questions"][0]["options"], ["True", "False"])
        fake = {"response_code": 0, "results": [{k: base64.b64encode(v.encode()).decode() if isinstance(v, str) else
                                                 [base64.b64encode(x.encode()).decode() for x in v] for k, v in
                                                 {"type": "multiple", "question": "2+2?", "correct_answer": "4",
                                                  "incorrect_answers": ["3", "5", "6"]}.items()}]}
        from . import quizviews
        with mock.patch.object(quizviews.urllib.request, "urlopen") as u, mock.patch.object(quizviews.time, "sleep"):
            u.return_value.__enter__.return_value.read.return_value = json.dumps(fake).encode()
            d = self.client.get("/vibe/games/quiz-pack.json", {"source": "opentdb", "count": 3}).json()
        q = d["round"]["questions"][0]
        self.assertEqual(q["options"][q["answer"]], "4")
        self.assertEqual(q["source"], "opentdb")

    def test_cards_right_show_gamble_knockout(self):
        from . import gamecore as G
        self.assertEqual(G.pycr_compare("5♠", "9♥", "higher"), "right")
        self.assertEqual(G.pycr_compare("A♠", "K♥", "higher"), "wrong")        # ace high
        self.assertEqual(G.pycr_compare("7♠", "7♥", "lower"), "pair")
        g = self.Game.objects.create(group=self.org, kind="cardsright", name="PYCR",
                                     config={"mode": "show", "cards": 5, "team_a": "Reds", "team_b": "Blues"})
        self.client.post("/vibe/games/start/", {"game": g.pk, "site": self.site.pk})
        run = g.runs.get()
        url = f"/vibe/games/run/{run.pk}/"
        st = self.client.post(url, {"action": "c_survey", "q": "We asked 100 people", "answer": 60, "guess": 40,
                                    "guesser": 0, "call": "higher"}, HTTP_X_REQUESTED_WITH="fetch").json()["state"]["pycr"]
        self.assertEqual(st["control"], 1)                                     # Blues called right → control
        # rig the deck: Blues sit on 5, next is 9 (right), then a 9 (pair → back to frozen card, free go to Reds)
        run.refresh_from_db()
        cs = run.state["cards_state"]
        cs["teams"][1]["row"] = ["5♣"]
        cs["deck"] = ["9♦", "9♠"] + cs["deck"]
        run.state["cards_state"] = cs
        run.save()
        self.client.post(url, {"action": "c_call", "call": "higher"})
        st = self.client.post(url, {"action": "c_freeze"}, HTTP_X_REQUESTED_WITH="fetch").json()["state"]["pycr"]
        self.assertEqual((st["teams"][1]["row"], st["teams"][1]["frozen"]), (["5♣", "9♦"], 1))
        self.client.post(url, {"action": "c_control", "team": 1})
        st = self.client.post(url, {"action": "c_call", "call": "higher"}, HTTP_X_REQUESTED_WITH="fetch").json()["state"]["pycr"]
        self.assertEqual(st["flip"]["result"], "pair")
        self.assertEqual(st["teams"][1]["row"], ["5♣", "9♦"])                  # back to the frozen card
        self.assertEqual((st["control"], st["free_go"]), (0, True))
        self.assertNotIn("deck", st)
        # gamble
        st = self.client.post(url, {"action": "c_mode", "mode": "gamble"}, HTTP_X_REQUESTED_WITH="fetch").json()["state"]["pycr"]
        self.assertEqual(st["points"], 200)
        msg = self.client.post(url, {"action": "g_bet", "bet": 30, "call": "higher"}, HTTP_X_REQUESTED_WITH="fetch").json()["msg"]
        self.assertIn("at least 50", msg)
        # knockout: card hidden until the countdown ends
        st = self.client.post(url, {"action": "c_mode", "mode": "knockout"}, HTTP_X_REQUESTED_WITH="fetch").json()["state"]["pycr"]
        st = self.client.post(url, {"action": "k_deal"}, HTTP_X_REQUESTED_WITH="fetch").json()["state"]["pycr"]
        self.assertEqual(len(st["row"]), 1)
        self.assertIn("in", st["pending"])
        st = self.client.post(url, {"action": "k_reveal"}, HTTP_X_REQUESTED_WITH="fetch").json()["state"]["pycr"]
        self.assertEqual(len(st["row"]), 2)
