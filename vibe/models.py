"""WEESvibe — background music, audio messages and screens for venues.

A customer (hosts.HostGroup, the org) has Sites (each venue). Each Site has one or
more Players (a Raspberry Pi box running vibe/player/weesvibe-player.py) that pull
their schedule from WSS, cache the media locally and keep playing offline.

What plays is decided by Schedule blocks on the site (day + time window -> a music
Playlist, a volume and optionally a screen Loop). Messages (adverts/announcements)
are dropped in between songs. Commands (skip, volume, override, reboot ...) are
queued here and picked up by the player on its next heartbeat.
"""
from datetime import timedelta
import secrets

from django.conf import settings
from django.db import models
from django.utils import timezone

DAYS = [(0, "Mon"), (1, "Tue"), (2, "Wed"), (3, "Thu"), (4, "Fri"), (5, "Sat"), (6, "Sun")]
ALL_DAYS = [d for d, _ in DAYS]


def new_token():
    return secrets.token_urlsafe(32)


class Site(models.Model):
    """One venue (a pub, a shop, a gym)."""
    group = models.ForeignKey("hosts.HostGroup", on_delete=models.CASCADE, related_name="vibe_sites",
                              help_text="The customer this venue belongs to.")
    name = models.CharField(max_length=120)
    address = models.CharField(max_length=255, blank=True)
    timezone = models.CharField(max_length=60, default="Europe/London")
    default_volume = models.PositiveSmallIntegerField(default=60, help_text="0–100, used outside any schedule block.")
    default_playlist = models.ForeignKey("vibe.Playlist", on_delete=models.SET_NULL, null=True, blank=True,
                                         related_name="default_for",
                                         help_text="What plays when no schedule block is active (blank = silence).")
    clean_only = models.BooleanField(default=True, help_text="Never play explicit (dirty) versions at this venue.")
    new_music_share = models.PositiveSmallIntegerField(
        default=0, choices=[(0, "None"), (10, "10% new music"), (25, "25% new music"), (40, "40% new music")],
        help_text="Mix in songs newly added to the WEES library that suit each playlist.")
    download_start = models.TimeField(default="06:00", help_text="Big downloads (playlist refreshes) happen in this window…")
    download_end = models.TimeField(default="10:00", help_text="…before the venue opens. Your own changes still go out straight away.")
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["group__name", "name"]

    def __str__(self):
        return self.name


class Track(models.Model):
    """A music file from the WEES library (the NAS Music-Videos share), as used by vibe playlists."""
    path = models.CharField(max_length=1000, unique=True, help_text="Absolute path on the WSS server (NAS mount).")
    artist = models.CharField(max_length=300, blank=True)
    title = models.CharField(max_length=300, blank=True)
    genre = models.CharField(max_length=120, blank=True)
    year = models.PositiveSmallIntegerField(null=True, blank=True)
    bpm = models.FloatField(null=True, blank=True)
    duration = models.FloatField(default=0)
    size = models.BigIntegerField(default=0)
    ext = models.CharField(max_length=10, default=".mp3")

    VIDEO_EXTS = (".mp4", ".m4v", ".webm", ".mov")

    class Meta:
        ordering = ["artist", "title"]

    @property
    def is_video(self):
        return self.ext.lower() in self.VIDEO_EXTS

    def __str__(self):
        return f"{self.artist} – {self.title}" if self.artist else self.title or self.path.rsplit("/", 1)[-1]


class Playlist(models.Model):
    """A music playlist. group blank = a WEES-curated playlist every customer can use."""
    group = models.ForeignKey("hosts.HostGroup", on_delete=models.CASCADE, null=True, blank=True,
                              related_name="vibe_playlists", help_text="Blank = WEES curated, available to everyone.")
    name = models.CharField(max_length=120)
    kind = models.CharField(max_length=5, default="audio", choices=[("audio", "Music"), ("video", "Music videos")],
                            help_text="Music videos play on the screen with their sound going to the amp.")
    description = models.CharField(max_length=255, blank=True)
    # How it was built from the library, so it can be rebuilt/refreshed later.
    criteria = models.JSONField(default=dict, blank=True)
    shuffle = models.BooleanField(default=True)
    REFRESH = [("off", "Off — stays as it is"), ("daily", "Station — renews every day"),
               ("weekly", "Weekly"), ("monthly", "Monthly")]
    refresh = models.CharField(max_length=8, default="off", choices=REFRESH,
                               help_text="Automatically swap some tracks for new ones matching the same filters.")
    refresh_pct = models.PositiveSmallIntegerField(default=20, help_text="Share of tracks swapped each refresh (%).")
    last_refreshed = models.DateTimeField(null=True, blank=True)
    # Linked from outside (Spotify / Deezer / M3U / pasted list) — see importer.py
    source_kind = models.CharField(max_length=10, blank=True)
    source_url = models.URLField(max_length=500, blank=True)
    source_sync = models.BooleanField(default=True, help_text="Re-sync from the link every morning.")
    source_total = models.PositiveIntegerField(default=0)
    source_missing = models.JSONField(default=list, blank=True)
    last_synced = models.DateTimeField(null=True, blank=True)
    tracks = models.ManyToManyField(Track, through="PlaylistTrack", related_name="playlists")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name

    @property
    def is_curated(self):
        return self.group_id is None


class PlaylistTrack(models.Model):
    playlist = models.ForeignKey(Playlist, on_delete=models.CASCADE, related_name="items")
    track = models.ForeignKey(Track, on_delete=models.CASCADE, related_name="items")
    position = models.PositiveIntegerField(default=0)
    pinned = models.BooleanField(default=False, help_text="Added by hand: refreshes never remove it.")
    added_at = models.DateTimeField(auto_now_add=True, null=True)

    class Meta:
        ordering = ["position"]
        constraints = [models.UniqueConstraint(fields=["playlist", "track"], name="uniq_vibe_pl_track")]


class MediaItem(models.Model):
    """A file in the customer's signage media library (images, videos, audio)."""
    group = models.ForeignKey("hosts.HostGroup", on_delete=models.CASCADE, related_name="vibe_media")
    name = models.CharField(max_length=160)
    file = models.FileField(upload_to="vibe/media/%Y/%m/")
    kind = models.CharField(max_length=10, choices=[("image", "Image"), ("video", "Video"), ("audio", "Audio")])
    size = models.BigIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return self.name

    @staticmethod
    def kind_for(filename):
        ext = filename.lower().rsplit(".", 1)[-1]
        if ext in ("mp4", "mov", "m4v", "webm", "mkv"):
            return "video"
        if ext in ("mp3", "wav", "m4a", "aac", "ogg", "flac"):
            return "audio"
        return "image"


class StreamSource(models.Model):
    """A live stream: radio/Icecast for venue audio, or HLS/RTSP/MP4 video for a screen zone."""
    group = models.ForeignKey("hosts.HostGroup", on_delete=models.CASCADE, null=True, blank=True,
                              related_name="vibe_streams", help_text="Blank = a WEES stream every customer can use.")
    name = models.CharField(max_length=120)
    url = models.URLField(max_length=500, help_text="http(s)://… (Icecast/Shoutcast/HLS/MP4) or rtsp://… (cameras).")
    kind = models.CharField(max_length=10, default="audio", choices=[("audio", "Audio (radio)"), ("video", "Video")])

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class Layout(models.Model):
    """A screen design (Xibo-style): a canvas split into zones (regions), each playing widgets."""
    group = models.ForeignKey("hosts.HostGroup", on_delete=models.CASCADE, related_name="vibe_layouts")
    name = models.CharField(max_length=120)
    width = models.PositiveIntegerField(default=1920)
    height = models.PositiveIntegerField(default=1080)
    background = models.CharField(max_length=20, default="#000000", help_text="Background colour.")
    background_media = models.ForeignKey(MediaItem, on_delete=models.SET_NULL, null=True, blank=True,
                                         related_name="+", limit_choices_to={"kind": "image"})
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class Region(models.Model):
    """A zone on a layout. Position/size in % of the canvas so layouts scale to any screen."""
    layout = models.ForeignKey(Layout, on_delete=models.CASCADE, related_name="regions")
    name = models.CharField(max_length=60, default="Zone")
    left = models.FloatField(default=0)
    top = models.FloatField(default=0)
    width = models.FloatField(default=100)
    height = models.FloatField(default=100)
    z = models.IntegerField(default=0)

    class Meta:
        ordering = ["z", "pk"]

    def __str__(self):
        return self.name


class Widget(models.Model):
    """One item in a zone's rotation."""
    KINDS = [("image", "Image"), ("video", "Video"), ("musicvideo", "Music video (from the music schedule)"),
             ("text", "Text"), ("ticker", "Scrolling ticker"),
             ("rss", "RSS / news feed"), ("clock", "Clock"), ("weather", "Weather"), ("countdown", "Countdown"),
             ("webpage", "Web page"), ("nowplaying", "Now playing (music)"), ("stream", "Live video stream")]
    region = models.ForeignKey(Region, on_delete=models.CASCADE, related_name="widgets")
    kind = models.CharField(max_length=12, choices=KINDS)
    position = models.PositiveIntegerField(default=0)
    duration = models.PositiveIntegerField(default=10, help_text="Seconds on screen (videos: 0 = play to the end).")
    media = models.ForeignKey(MediaItem, on_delete=models.SET_NULL, null=True, blank=True, related_name="widgets")
    stream = models.ForeignKey(StreamSource, on_delete=models.SET_NULL, null=True, blank=True, related_name="widgets")
    # Per-kind settings: text/html, colours, font size, url, lat/lon, target datetime, feed url, items...
    options = models.JSONField(default=dict, blank=True)
    active = models.BooleanField(default=True)

    class Meta:
        ordering = ["position", "pk"]

    def __str__(self):
        return f"{self.get_kind_display()}"


class Campaign(models.Model):
    """A rotation of layouts (Xibo campaign): each shows for its time, in order, then loops."""
    group = models.ForeignKey("hosts.HostGroup", on_delete=models.CASCADE, related_name="vibe_campaigns")
    name = models.CharField(max_length=120)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class CampaignItem(models.Model):
    campaign = models.ForeignKey(Campaign, on_delete=models.CASCADE, related_name="items")
    layout = models.ForeignKey(Layout, on_delete=models.CASCADE, related_name="campaign_items")
    position = models.PositiveIntegerField(default=0)
    seconds = models.PositiveIntegerField(default=60)

    class Meta:
        ordering = ["position", "pk"]


class Interrupt(models.Model):
    """A layout that interrupts the screens on a timer (e.g. a promo for 20 s every 10 min)."""
    group = models.ForeignKey("hosts.HostGroup", on_delete=models.CASCADE, related_name="vibe_interrupts")
    name = models.CharField(max_length=120)
    layout = models.ForeignKey(Layout, on_delete=models.CASCADE, related_name="interrupts")
    every_minutes = models.PositiveSmallIntegerField(default=10)
    seconds = models.PositiveSmallIntegerField(default=20, help_text="How long it shows each time.")
    days = models.JSONField(default=list, blank=True)
    start = models.TimeField(null=True, blank=True)
    end = models.TimeField(null=True, blank=True)
    starts_on = models.DateField(null=True, blank=True)
    ends_on = models.DateField(null=True, blank=True)
    sites = models.ManyToManyField("vibe.Site", blank=True, related_name="interrupts",
                                   help_text="Blank = all of this customer's venues.")
    active = models.BooleanField(default=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class Schedule(models.Model):
    """A time block at a site: on these days between start and end, play this playlist at this volume."""
    site = models.ForeignKey(Site, on_delete=models.CASCADE, related_name="schedules")
    name = models.CharField(max_length=80, blank=True, help_text="e.g. 'Lunch', 'Friday night'.")
    days = models.JSONField(default=list, help_text="Weekday numbers 0=Mon … 6=Sun.")
    start = models.TimeField()
    end = models.TimeField(help_text="May be earlier than start for overnight blocks (e.g. 20:00–02:00).")
    playlist = models.ForeignKey(Playlist, on_delete=models.SET_NULL, null=True, blank=True, related_name="schedules")
    volume = models.PositiveSmallIntegerField(default=60)
    video_playlist = models.ForeignKey(Playlist, on_delete=models.SET_NULL, null=True, blank=True,
                                       related_name="mixed_into", limit_choices_to={"kind": "video"},
                                       help_text="Mix music videos in between the songs…")
    video_share = models.PositiveSmallIntegerField(default=0, help_text="…this % of the time (e.g. 25 = every 4th).")
    stream = models.ForeignKey(StreamSource, on_delete=models.SET_NULL, null=True, blank=True, related_name="schedules",
                               limit_choices_to={"kind": "audio"},
                               help_text="Play this live stream instead of the playlist (the playlist is the fallback).")
    layout = models.ForeignKey(Layout, on_delete=models.SET_NULL, null=True, blank=True, related_name="schedules",
                               help_text="Screen layout for this block.")
    campaign = models.ForeignKey(Campaign, on_delete=models.SET_NULL, null=True, blank=True, related_name="schedules",
                                 help_text="Or a rotation of layouts (overrides the single layout).")
    priority = models.PositiveSmallIntegerField(default=0, help_text="Higher wins when blocks overlap.")
    active = models.BooleanField(default=True)

    class Meta:
        ordering = ["start", "pk"]

    def __str__(self):
        return self.name or f"{self.start:%H:%M}–{self.end:%H:%M}"

    def covers(self, local_dt):
        """Is this block active at the venue-local datetime local_dt? Handles overnight blocks."""
        if not self.active:
            return False
        days = [int(d) for d in (self.days or [])]
        t, wd = local_dt.time(), local_dt.weekday()
        if self.start <= self.end:
            return wd in days and self.start <= t < self.end
        # overnight: today from start, or carried over from yesterday until end
        return (wd in days and t >= self.start) or ((wd - 1) % 7 in days and t < self.end)


class Message(models.Model):
    """An audio message / advert played between songs."""
    group = models.ForeignKey("hosts.HostGroup", on_delete=models.CASCADE, related_name="vibe_messages")
    name = models.CharField(max_length=120)
    audio = models.FileField(upload_to="vibe/messages/%Y/%m/", help_text="MP3/WAV/M4A.")
    every_songs = models.PositiveSmallIntegerField(default=4, help_text="Play after every N songs.")
    days = models.JSONField(default=list, blank=True, help_text="Weekdays it runs (blank = every day).")
    start = models.TimeField(null=True, blank=True)
    end = models.TimeField(null=True, blank=True)
    starts_on = models.DateField(null=True, blank=True)
    ends_on = models.DateField(null=True, blank=True)
    sites = models.ManyToManyField(Site, blank=True, related_name="messages",
                                   help_text="Blank = all of this customer's sites.")
    active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class Player(models.Model):
    """A WEESvibe Player box at a site."""
    site = models.ForeignKey(Site, on_delete=models.CASCADE, related_name="players")
    name = models.CharField(max_length=80, default="Main")
    token = models.CharField(max_length=64, unique=True, default=new_token, editable=False)
    zone = models.CharField(max_length=80, blank=True, help_text="e.g. Bar, Restaurant, Garden.")
    # Last reported state from the box (heartbeat).
    last_seen = models.DateTimeField(null=True, blank=True)
    status = models.JSONField(default=dict, blank=True)
    version = models.CharField(max_length=40, blank=True)
    ip = models.GenericIPAddressField(null=True, blank=True)
    screenshot = models.ImageField(upload_to="vibe/shots/", null=True, blank=True)
    screenshot_at = models.DateTimeField(null=True, blank=True)
    watch_until = models.DateTimeField(null=True, blank=True, help_text="Send screenshots every few seconds until then.")
    listen_until = models.DateTimeField(null=True, blank=True, help_text="Stream the audio output until then.")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["site__name", "name"]

    def __str__(self):
        return f"{self.site} · {self.name}"

    ONLINE_SECONDS = 90

    @property
    def online(self):
        return bool(self.last_seen and (timezone.now() - self.last_seen).total_seconds() < self.ONLINE_SECONDS)

    def regen_token(self):
        self.token = new_token()
        self.save(update_fields=["token"])


class Command(models.Model):
    """A remote control action queued for a player (picked up on its next heartbeat)."""
    KINDS = [("skip", "Skip track"), ("volume", "Set volume"), ("override", "Override playlist"),
             ("clear_override", "Back to schedule"), ("message", "Play message now"),
             ("takeover", "Screen takeover"), ("clear_takeover", "End screen takeover"),
             ("screenshot", "Screenshot"), ("clip", "Play quiz clip"), ("sync", "Sync now"), ("restart", "Restart player"), ("reboot", "Reboot box")]
    player = models.ForeignKey(Player, on_delete=models.CASCADE, related_name="commands")
    kind = models.CharField(max_length=20, choices=KINDS)
    args = models.JSONField(default=dict, blank=True)
    status = models.CharField(max_length=10, default="queued",
                              choices=[("queued", "Queued"), ("sent", "Sent"), ("done", "Done"), ("failed", "Failed")])
    result = models.CharField(max_length=255, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    done_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]


class Play(models.Model):
    """What a player actually played (for the venue's history and music reporting)."""
    player = models.ForeignKey(Player, on_delete=models.CASCADE, related_name="plays")
    kind = models.CharField(max_length=10, default="music", choices=[("music", "Music"), ("message", "Message")])
    track = models.ForeignKey(Track, on_delete=models.SET_NULL, null=True, blank=True)
    message = models.ForeignKey(Message, on_delete=models.SET_NULL, null=True, blank=True)
    title = models.CharField(max_length=300, blank=True)
    artist = models.CharField(max_length=300, blank=True)
    started_at = models.DateTimeField(db_index=True)

    class Meta:
        ordering = ["-started_at"]


class ScreenPlay(models.Model):
    """Proof of play: what actually showed on a player's screen, and for how long."""
    player = models.ForeignKey(Player, on_delete=models.CASCADE, related_name="screen_plays")
    layout = models.ForeignKey(Layout, on_delete=models.SET_NULL, null=True, blank=True)
    widget = models.ForeignKey(Widget, on_delete=models.SET_NULL, null=True, blank=True)
    media = models.ForeignKey(MediaItem, on_delete=models.SET_NULL, null=True, blank=True)
    label = models.CharField(max_length=200, blank=True)
    interrupt = models.BooleanField(default=False)
    started_at = models.DateTimeField(db_index=True)
    seconds = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["-started_at"]


class Blocked(models.Model):
    """A song/video a customer never wants played at their venues (the 'block' button)."""
    group = models.ForeignKey("hosts.HostGroup", on_delete=models.CASCADE, related_name="vibe_blocked")
    track = models.ForeignKey(Track, on_delete=models.CASCADE, null=True, blank=True, related_name="blocked_by")
    artist = models.CharField(max_length=300, blank=True, help_text="Block every song by this artist.")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [models.UniqueConstraint(fields=["group", "track"], name="uniq_vibe_blocked")]

    def __str__(self):
        return f"artist {self.artist}" if self.artist else str(self.track)


class NewMusic(models.Model):
    """Today's 'new music' picks for one venue's playlist (its new-music share), rebuilt each morning."""
    site = models.ForeignKey(Site, on_delete=models.CASCADE, related_name="new_music")
    playlist = models.ForeignKey(Playlist, on_delete=models.CASCADE, related_name="new_music")
    tracks = models.ManyToManyField(Track, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["site", "playlist"], name="uniq_vibe_newmusic")]


class VibeAccess(models.Model):
    """A customer user's role in WEESvibe and (optionally) the venues they're limited to.
    WEES staff (no org) don't need one: they see everything."""
    ADMIN, MANAGER, STAFF = "admin", "manager", "staff"
    ROLES = [(ADMIN, "Organisation admin — everything, including users"),
             (MANAGER, "Manager — music, adverts, screens and schedules"),
             (STAFF, "Staff — day-to-day: now playing, volume, messages, games")]
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="vibe_access")
    role = models.CharField(max_length=8, choices=ROLES, default=STAFF)
    sites = models.ManyToManyField(Site, blank=True, related_name="users",
                                   help_text="Limit to these venues (blank = every venue of the organisation).")
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.user} ({self.role})"


class VibeLicence(models.Model):
    """An organisation's WEESvibe licence (mirrors product "weesvibe" on the WEES licence server)."""
    ACTIVE, SUSPENDED = "active", "suspended"
    group = models.OneToOneField("hosts.HostGroup", on_delete=models.CASCADE, related_name="vibe_licence")
    plan = models.CharField(max_length=16, default="trial")
    features = models.JSONField(default=list, blank=True)
    max_venues = models.PositiveIntegerField(default=1, help_text="0 = unlimited")
    max_players = models.PositiveIntegerField(default=2, help_text="0 = unlimited")
    status = models.CharField(max_length=10, default=ACTIVE, choices=[(ACTIVE, "Active"), (SUSPENDED, "Suspended")])
    expires_at = models.DateTimeField(null=True, blank=True)
    notes = models.CharField(max_length=200, blank=True)
    license_id = models.CharField(max_length=64, blank=True)
    synced_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.group} · {self.plan_name}"

    @property
    def plan_name(self):
        from .licence import PLANS
        return PLANS.get(self.plan, {}).get("name", self.plan.title())

    def has(self, feature):
        return feature in (self.features or [])

    @property
    def expired(self):
        return bool(self.expires_at and self.expires_at < timezone.now())

    @property
    def usable(self):
        """Venue boxes still get content: active, and not past expiry + grace."""
        from .licence import GRACE_DAYS
        if self.status != self.ACTIVE:
            return False
        return not (self.expires_at and self.expires_at + timedelta(days=GRACE_DAYS) < timezone.now())

    @property
    def state_label(self):
        if self.status != self.ACTIVE:
            return "Suspended"
        if self.expired:
            return "Expired (grace)" if self.usable else "Expired"
        if self.plan == "trial":
            return "Trial"
        return "Active"

    @property
    def days_left(self):
        if not self.expires_at:
            return None
        return (self.expires_at - timezone.now()).days


# --- games -------------------------------------------------------------------------------------------

def _seed():
    return secrets.token_hex(8)


def _run_token():
    return secrets.token_urlsafe(18)

class Game(models.Model):
    """A venue game: spin the wheel, 90/75-ball bingo, music bingo, prize draw, quiz, higher or lower."""
    WHEEL, BINGO90, BINGO75, MUSICBINGO, RAFFLE, QUIZ, HIGHERLOWER, CARDSRIGHT = (
        "wheel", "bingo90", "bingo75", "musicbingo", "raffle", "quiz", "higherlower", "cardsright")
    KINDS = [(WHEEL, "Spin the wheel"), (BINGO90, "Bingo — 90 ball"), (BINGO75, "Bingo — 75 ball"),
             (MUSICBINGO, "Music bingo"), (RAFFLE, "Prize draw / raffle"), (QUIZ, "Quiz"),
             (HIGHERLOWER, "Higher or lower"), (CARDSRIGHT, "Play Your Cards Right")]
    group = models.ForeignKey("hosts.HostGroup", on_delete=models.CASCADE, null=True, blank=True,
                              related_name="vibe_games")
    kind = models.CharField(max_length=12, choices=KINDS)
    name = models.CharField(max_length=120)
    # wheel: {"segments": [{"label","colour","weight"}]}; quiz: {"questions": [{"q","options":[..],"answer":i,"seconds"}]}
    # musicbingo: {"playlist": id}; all: {"theme": "neon|classic|gold", "prize": "..."}
    config = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class TicketBook(models.Model):
    """A numbered run of printable tickets (bingo / music bingo / raffle) — serial = prefix + number.
    Ticket contents are generated from seed + serial, so nothing per ticket is stored."""
    group = models.ForeignKey("hosts.HostGroup", on_delete=models.CASCADE, null=True, blank=True,
                              related_name="vibe_ticketbooks")
    game = models.ForeignKey(Game, on_delete=models.CASCADE, related_name="books")
    name = models.CharField(max_length=120)
    prefix = models.CharField(max_length=8, blank=True, help_text="e.g. KA — serials print as KA-000123")
    first = models.PositiveIntegerField(default=1)
    last = models.PositiveIntegerField(default=500)
    seed = models.CharField(max_length=32, default=_seed, editable=False)
    token = models.CharField(max_length=32, unique=True, default=_run_token, editable=False)
    price = models.CharField(max_length=30, blank=True, help_text="Printed on the ticket, e.g. £1 or FREE")
    organiser = models.CharField(max_length=200, blank=True,
                                 help_text="Organiser name + address (required on UK customer-lottery tickets)")
    footer = models.CharField(max_length=200, blank=True, help_text="Small print, e.g. 18+ only. Not transferable.")
    pool = models.JSONField(default=list, blank=True, help_text="Music bingo: the track ids tickets are drawn from")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.name} ({self.serial(self.first)}–{self.serial(self.last)})"

    def serial(self, n):
        return f"{self.prefix + '-' if self.prefix else ''}{int(n):06d}"

    def number(self, serial):
        """'KA-000123' / '123' → 123 if it belongs to this book, else None."""
        s = str(serial).strip().upper()
        if self.prefix and s.startswith(self.prefix.upper()):
            s = s[len(self.prefix):].lstrip("-_ ")
        try:
            n = int(s)
        except ValueError:
            return None
        return n if self.first <= n <= self.last else None

    @property
    def count(self):
        return self.last - self.first + 1

    @property
    def first_serial(self):
        return self.serial(self.first)

    @property
    def last_serial(self):
        return self.serial(self.last)


class GameRun(models.Model):
    """One game being played at a venue now (or played earlier): its live state drives the screen."""
    game = models.ForeignKey(Game, on_delete=models.CASCADE, related_name="runs")
    site = models.ForeignKey(Site, on_delete=models.CASCADE, related_name="game_runs")
    book = models.ForeignKey(TicketBook, on_delete=models.SET_NULL, null=True, blank=True, related_name="runs")
    serial_from = models.PositiveIntegerField(null=True, blank=True, help_text="Only tickets in this range are in play")
    serial_to = models.PositiveIntegerField(null=True, blank=True)
    token = models.CharField(max_length=32, unique=True, default=_run_token, editable=False)
    active = models.BooleanField(default=True)
    on_screen = models.BooleanField(default=True)
    state = models.JSONField(default=dict, blank=True)
    rev = models.PositiveIntegerField(default=0)
    started_at = models.DateTimeField(auto_now_add=True)
    ended_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-started_at"]

    def __str__(self):
        return f"{self.game} @ {self.site}"

    def in_play(self, n):
        lo = self.serial_from or (self.book.first if self.book else 0)
        hi = self.serial_to or (self.book.last if self.book else 0)
        return lo <= n <= hi


class QuizTeam(models.Model):
    """A team playing a quiz on their phone (joined by QR code, no app or account)."""
    run = models.ForeignKey(GameRun, on_delete=models.CASCADE, related_name="teams")
    name = models.CharField(max_length=40)
    token = models.CharField(max_length=32, unique=True, default=_run_token, editable=False)
    joker_round = models.IntegerField(null=True, blank=True, help_text="Round index the team's joker doubles")
    bonus = models.IntegerField(default=0, help_text="Points added/removed by the host")
    kicked = models.BooleanField(default=False)
    joined_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["joined_at"]
        constraints = [models.UniqueConstraint(fields=["run", "name"], name="vibe_quizteam_unique_name")]

    def __str__(self):
        return self.name


class QuizAnswer(models.Model):
    run = models.ForeignKey(GameRun, on_delete=models.CASCADE, related_name="answers")
    team = models.ForeignKey(QuizTeam, on_delete=models.CASCADE, related_name="answers")
    r = models.PositiveSmallIntegerField()
    q = models.PositiveSmallIntegerField()
    value = models.JSONField(default=None, null=True)
    ms = models.PositiveIntegerField(default=0, help_text="Milliseconds after the question opened")
    clues_seen = models.PositiveSmallIntegerField(default=0)
    correct = models.BooleanField(null=True, help_text="None = waiting for the host to mark")
    points = models.IntegerField(default=0)
    marked_by_host = models.BooleanField(default=False)
    at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["ms"]
        constraints = [models.UniqueConstraint(fields=["team", "r", "q"], name="vibe_quizanswer_once")]
