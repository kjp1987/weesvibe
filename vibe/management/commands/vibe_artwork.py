from django.core.management.base import BaseCommand

from vibe import artwork


class Command(BaseCommand):
    help = "Download album/track art for the WEES library (resumable; Deezer → iTunes → embedded → video frame)."

    def add_arguments(self, p):
        p.add_argument("--limit", type=int, default=None, help="stop after this many songs")
        p.add_argument("--hours", type=float, default=None, help="stop after this many hours")
        p.add_argument("--workers", type=int, default=6)

    def handle(self, limit, hours, workers, **kw):
        def progress(s):
            self.stdout.write(f"{s['done']} looked up, {s['found']} found "
                              f"(deezer {s['deezer']}, itunes {s['itunes']}, file {s['file']}, frame {s['frame']})")
            self.stdout.flush()
        s = artwork.run(limit=limit, hours=hours, workers=workers, progress=progress)
        progress(s)
