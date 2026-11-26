"""WEESvibe's morning job (systemd timer, 05:30 UK time): rescan the NAS library for new/removed music,
then refresh due playlists and rebuild each venue's new-music picks. Venue boxes then download the
changes in their download window (default 06:00–10:00)."""
from django.conf import settings
from django.core.management.base import BaseCommand

from vibe import core, refresh
from vibe.library_scan import rescan


class Command(BaseCommand):
    help = "Rescan the music library, refresh playlists and rebuild new-music picks."

    def add_arguments(self, parser):
        parser.add_argument("--skip-rescan", action="store_true")
        parser.add_argument("--rescan-only", action="store_true")
        parser.add_argument("--dry-run", action="store_true", help="Rescan without writing the library DB.")

    def handle(self, *a, **o):
        say = lambda m: self.stdout.write(m)  # noqa: E731
        if not o["skip_rescan"]:
            root = getattr(settings, "VIBE_LIBRARY_ROOT", "/mnt/weescrate")
            try:
                rescan(root, core.LIBRARY_DB, log=say, dry_run=o["dry_run"])
            except Exception as e:  # noqa: BLE001 — still refresh from the library we have
                say(f"rescan skipped: {e}")
        if not o["rescan_only"] and not o["dry_run"]:
            say(f"refresh: {refresh.nightly(say)}")
            try:                                   # fast "Browse music" index
                from vibe import browse_index
                say(f"browse index: {browse_index.build()} songs")
            except Exception as e:  # noqa: BLE001
                say(f"browse index skipped: {e}")
            try:                                   # Spotify / Deezer / M3U linked playlists
                from vibe import importer
                say(f"linked playlists: {importer.resync_linked(say)} synced")
            except Exception as e:  # noqa: BLE001
                say(f"linked playlists skipped: {e}")
            try:                                   # licences changed on the licence server
                from vibe import licence
                say(f"licences: {licence.sync_from_server()} changed")
            except Exception as e:  # noqa: BLE001
                say(f"licence sync skipped: {e}")
            try:                                   # art for new songs (and retries), 45-minute budget
                from vibe import artwork
                say(f"artwork: {artwork.run(hours=0.75)}")
            except Exception as e:  # noqa: BLE001
                say(f"artwork skipped: {e}")
