#!/usr/bin/env python3
"""WEESvibe Player — the venue box (Raspberry Pi 5 + DAC HAT + HDMI screen).

Pulls its schedule, playlists, messages and screen layouts from WSS, caches every file locally,
plays the music with mpv and draws the screens in a kiosk browser (cage + Chromium) from a
small local web server. Keeps playing the schedule when the internet is down.
Reports what it's doing every 15 s and takes remote commands (skip, volume, override,
message, sync, restart, reboot). Python 3 standard library + mpv only.

Config: /etc/weesvibe/player.json  {"server": "https://support.wees.uk", "token": "...", "audio": "dacpro"}
State:  /var/lib/weesvibe/ (config.json, state.json, plays.json, cache/)
"""
import json
import logging
import os
import random
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

VERSION = "1.4.0"
CONF_FILE = Path(os.environ.get("WEESVIBE_CONF", "/etc/weesvibe/player.json"))
STATE_DIR = Path(os.environ.get("WEESVIBE_STATE", "/var/lib/weesvibe"))
RUN_DIR = Path(os.environ.get("WEESVIBE_RUN", "/run/weesvibe"))
CACHE = STATE_DIR / "cache"
HEARTBEAT_S, SYNC_S, TICK_S = 15, 300, 0.5
WEB_PORT = int(os.environ.get("WEESVIBE_WEB_PORT", "8090"))
WEB_FILES = ("screen.html", "screen.js", "hls.min.js")
SHOT_EVERY_S, SHOT_LIVE_S = 300, 3
FADE_STEPS = 10
ARTIST_GAP_S = 45 * 60          # the same artist no more than once every 45 minutes (when the pool allows)
SAME_TIME_WINDOW_S = 30 * 60    # …and not the same song at the same time of day as yesterday
BULK_FILES, BULK_BYTES = 30, 400 * 1024 * 1024   # bigger than this = wait for the venue's download window

log = logging.getLogger("weesvibe")


# --- small utilities ---------------------------------------------------------------

def load_json(path, default):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return default


def save_json(path, data):
    path = Path(path)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data))
    os.replace(tmp, path)


def hm(s):
    h, m = (s or "00:00").split(":")[:2]
    return int(h) * 60 + int(m)


def in_window(now_min, start, end):
    """Is now (minutes since midnight) inside start–end (HH:MM)? Handles overnight windows."""
    if not start or not end:
        return True
    a, b = hm(start), hm(end)
    return a <= now_min < b if a <= b else (now_min >= a or now_min < b)


def cpu_temp():
    try:
        return round(int(Path("/sys/class/thermal/thermal_zone0/temp").read_text()) / 1000, 1)
    except (OSError, ValueError):
        return None


def alsa_device(kind):
    """Pick the ALSA device for the configured sound card (mpv --audio-device)."""
    want = {"dacpro": ("dac", "iqaudio"), "dacplus": ("dac", "iqaudio"), "hifiberry-xlr": ("hifiberry",),
            "hifiberry-dacplus": ("hifiberry",), "usb": ("usb",), "hdmi": ("vc4hdmi0", "hdmi")}.get(kind or "dacpro", ())
    try:
        cards = Path("/proc/asound/cards").read_text().splitlines()
    except OSError:
        return "auto"
    for line in cards:
        parts = line.split("[", 1)
        if len(parts) < 2 or "]" not in parts[1]:
            continue
        card_id = parts[1].split("]", 1)[0].strip()
        if any(w in line.lower() for w in want):
            return f"alsa/plughw:CARD={card_id}"
    return "auto"


# --- WSS API ------------------------------------------------------------------------

class Api:
    def __init__(self, server, token):
        self.server, self.token = server.rstrip("/"), token

    def _req(self, path, data=None, timeout=20):
        url = path if path.startswith("http") else self.server + path
        body = json.dumps(data).encode() if data is not None else None
        req = urllib.request.Request(url, data=body, method="POST" if body is not None else "GET",
                                     headers={"Authorization": f"Bearer {self.token}",
                                              "Content-Type": "application/json",
                                              "User-Agent": f"WEESvibe-Player/{VERSION}"})
        return urllib.request.urlopen(req, timeout=timeout)

    def get_json(self, path):
        with self._req(path) as r:
            return json.loads(r.read())

    def post_json(self, path, data):
        with self._req(path, data) as r:
            return json.loads(r.read() or b"{}")

    def download(self, url, dest, size=0):
        tmp = dest.with_suffix(dest.suffix + ".part")
        with self._req(url, timeout=120) as r, open(tmp, "wb") as f:
            shutil.copyfileobj(r, f, 1024 * 256)
        if size and tmp.stat().st_size != size:
            tmp.unlink(missing_ok=True)
            raise IOError(f"size mismatch for {dest.name}")
        os.replace(tmp, dest)


# --- mpv control over its JSON IPC socket -------------------------------------------------

class Mpv:
    def __init__(self, name, args):
        self.sock_path = RUN_DIR / f"{name}.sock"
        self.args, self.name, self.proc = args, name, None
        self.lock = threading.Lock()

    def start(self):
        if self.proc and self.proc.poll() is None:
            return
        self.sock_path.unlink(missing_ok=True)
        cmd = ["mpv", "--idle=yes", "--no-terminal", "--really-quiet",
               f"--input-ipc-server={self.sock_path}", *self.args]
        log.info("starting mpv %s", self.name)
        self.proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(50):
            if self.sock_path.exists():
                return
            time.sleep(0.1)

    def alive(self):
        return self.proc is not None and self.proc.poll() is None

    def cmd(self, *command):
        with self.lock:
            if not self.alive():
                self.start()
            try:
                s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                s.settimeout(3)
                s.connect(str(self.sock_path))
                s.sendall((json.dumps({"command": list(command)}) + "\n").encode())
                buf = b""
                while True:
                    chunk = s.recv(65536)
                    if not chunk:
                        break
                    buf += chunk
                    for line in buf.split(b"\n"):
                        if not line.strip():
                            continue
                        msg = json.loads(line)
                        if "event" not in msg:   # skip async events, return the reply
                            s.close()
                            return msg.get("data") if msg.get("error") == "success" else None
                s.close()
            except (OSError, ValueError):
                return None
        return None

    def get(self, prop):
        return self.cmd("get_property", prop)

    def set(self, prop, value):
        return self.cmd("set_property", prop, value)

    def stop(self):
        if self.alive():
            self.proc.terminate()


# --- the player ------------------------------------------------------------------------

class Player:
    def __init__(self, conf):
        self.conf = conf
        self.api = Api(conf["server"], conf["token"])
        for d in (STATE_DIR, CACHE / "track", CACHE / "message", CACHE / "media", CACHE / "web", RUN_DIR, RUN_DIR / "hls"):
            d.mkdir(parents=True, exist_ok=True)
        self.cfg = load_json(STATE_DIR / "config.json", {})
        self.state = load_json(STATE_DIR / "state.json", {})      # override + manual volume survive restarts
        self.plays = load_json(STATE_DIR / "plays.json", [])
        self.errors = []
        self.lock = threading.Lock()
        self.wake_sync = threading.Event()
        self.audio = Mpv("audio", ["--no-video", "--gapless-audio=weak", "--volume-max=100",
                                   f"--audio-device={conf.get('audio_device') or alsa_device(conf.get('audio'))}"])
        self.now = {}                 # what the audio player is doing
        self.current = None           # (kind, id) loaded in mpv
        self.bag = {}                 # playlist id -> remaining shuffled track ids
        self.songs_since = {}         # message id -> songs since it last played
        self.pending_message = None
        self.volume_now = None
        self.block_name = None
        self.screen_state = "off"
        self.screen_key = None
        self.widget_data = load_json(STATE_DIR / "widgets.json", {})
        self.proofs = load_json(STATE_DIR / "proofs.json", [])
        self.irq_last = {}            # interrupt id -> when it last showed
        self.irq_live = None          # (interrupt, until)
        self.rtsp = {}                # widget id -> ffmpeg process (camera -> local HLS)
        self.listen = None            # {"push", "until"} from WSS while someone listens in
        self.listen_proc = None
        self.watch_until = 0
        self.shot_now = threading.Event()
        self.stream_fail_until = 0    # live stream failed: use the playlist until then
        self.streaming = None
        self.mv = None                # music video now on screen: {"id", "started", "until", "key"}
        self.mv_seq = 0
        self.mix_n = 0                # items played in a song+video mixed block
        self.history = load_json(STATE_DIR / "history.json", [])   # [[ts, track id, artist], …] last 2 days
        self.force_sync = True        # first sync after start / "Sync now": ignore the download window
        self.pending_downloads = 0

    # --- helpers
    def err(self, text):
        log.warning(text)
        with self.lock:
            self.errors = ([text] + [e for e in self.errors if e != text])[:5]

    def tz(self):
        try:
            return ZoneInfo(self.cfg.get("site", {}).get("timezone") or "Europe/London")
        except Exception:  # noqa: BLE001
            return ZoneInfo("Europe/London")

    def media_path(self, kind, mid, ext):
        return CACHE / kind / f"{mid}{ext or ''}"

    def cached(self, kind, mid):
        info = (self.cfg.get("tracks", {}).get(str(mid)) if kind == "track" else None)
        ext = info.get("ext") if info else None
        if kind == "message":
            m = next((x for x in self.cfg.get("messages", []) if x["id"] == mid), None)
            ext = m and m.get("ext")
        if kind == "media":
            ext = (self.cfg.get("media", {}).get(str(mid)) or {}).get("ext")
        p = self.media_path(kind, mid, ext)
        return p if p.exists() else None

    # --- what should play now
    def active_block(self, now):
        mins, wd = now.hour * 60 + now.minute, now.weekday()
        live = []
        for b in self.cfg.get("schedule", []):
            a, e = hm(b["start"]), hm(b["end"])
            days = b.get("days") or []
            if a <= e:
                on = wd in days and a <= mins < e
            else:
                on = (wd in days and mins >= a) or ((wd - 1) % 7 in days and mins < e)
            if on:
                live.append(b)
        live.sort(key=lambda b: (b.get("priority", 0), hm(b["start"])), reverse=True)
        return live[0] if live else None

    def desired(self):
        """(playlist_id, volume, block_name, loop_id) from override > schedule > site default."""
        now = datetime.now(self.tz())
        site = self.cfg.get("site", {})
        blk = self.active_block(now)
        pl, vol, name, stream = (blk.get("playlist"), blk.get("volume", 60), blk.get("name"), blk.get("stream")) if blk \
            else (site.get("default_playlist"), site.get("default_volume", 60), None, None)
        ov = self.state.get("override")
        if ov:
            if time.time() < ov.get("until", 0):
                pl, name, stream = ov["playlist"], f"Override: {ov.get('name', '')}", None
            else:
                self.state.pop("override", None)
                save_json(STATE_DIR / "state.json", self.state)
        mv = self.state.get("manual_volume")
        if mv and mv.get("block") == (blk or {}).get("id"):
            vol = mv["volume"]
        elif mv:                      # block changed: the schedule's volume takes over again
            self.state.pop("manual_volume", None)
            save_json(STATE_DIR / "state.json", self.state)
        return pl, vol, name, stream, blk

    def _recent(self, tid, artist):
        """Would playing this now break the repeat rules?"""
        now = time.time()
        a = (artist or "").strip().lower()
        for ts, h_tid, h_artist in self.history:
            if a and h_artist == a and now - ts < ARTIST_GAP_S:
                return True
            if h_tid == tid and abs((now - ts) - 86400) < SAME_TIME_WINDOW_S:
                return True
        return False

    def remember(self, tid, artist):
        now = time.time()
        self.history = [h for h in self.history if now - h[0] < 2 * 86400][-3000:]
        self.history.append([now, tid, (artist or "").strip().lower()])

    def next_track(self, pl_id):
        pl = self.cfg.get("playlists", {}).get(str(pl_id))
        if not pl:
            return None
        ids = [t for t in pl.get("tracks", []) if self.cached("track", t)]
        if not ids:
            return None
        bag = [t for t in self.bag.get(pl_id, []) if t in ids]
        if not bag:
            bag = list(ids)
            if pl.get("shuffle", True):
                random.shuffle(bag)
                last = self.current[1] if self.current and self.current[0] in ("track", "video") else None
                if len(bag) > 1 and bag[0] == last:     # never the same song twice in a row
                    bag.append(bag.pop(0))
        # Every track plays once before any repeats; within that, skip ahead past a track whose artist
        # played in the last 45 min (or that played at this time yesterday) if a better one is waiting.
        pick = 0
        tracks = self.cfg.get("tracks", {})
        for i, t in enumerate(bag[:40]):
            if not self._recent(t, tracks.get(str(t), {}).get("artist")):
                pick = i
                break
        tid = bag.pop(pick)
        self.bag[pl_id] = bag
        return tid

    def due_message(self):
        now = datetime.now(self.tz())
        mins, today = now.hour * 60 + now.minute, now.date()
        for m in self.cfg.get("messages", []):
            if m.get("days") and now.weekday() not in m["days"]:
                continue
            if not in_window(mins, m.get("start"), m.get("end")):
                continue
            if m.get("starts_on") and today < date.fromisoformat(m["starts_on"]):
                continue
            if m.get("ends_on") and today > date.fromisoformat(m["ends_on"]):
                continue
            if self.songs_since.get(m["id"], 0) >= max(1, m.get("every_songs", 4)) and self.cached("message", m["id"]):
                return m
        return None

    # --- audio loop
    def set_volume(self, target):
        if self.volume_now is None:
            self.audio.set("volume", target)
        elif self.volume_now != target:
            step = (target - self.volume_now) / FADE_STEPS
            for i in range(1, FADE_STEPS + 1):
                self.audio.set("volume", round(self.volume_now + step * i))
                time.sleep(0.08)
        self.volume_now = target

    def play_file(self, kind, mid, path, title, artist):
        self.audio.cmd("loadfile", str(path), "replace")
        self.audio.set("pause", False)
        self.current = (kind, mid)
        if kind == "track":
            self.remember(mid, artist)
        self.now = {"kind": kind, "id": mid, "title": title, "artist": artist,
                    "started": datetime.now().astimezone().isoformat()}
        with self.lock:
            self.plays.append({"kind": kind, "track": mid if kind == "track" else None,
                               "message": mid if kind == "message" else None,
                               "title": title, "artist": artist, "started_at": self.now["started"]})
            self.plays = self.plays[-1000:]

    def audio_tick(self):
        cu = getattr(self, "clip_until", 0)
        if cu:
            if time.time() < cu:
                return                                   # a quiz clip is playing
            self.clip_until = 0
            self.audio.cmd("stop")
            self.current, self.now = None, {}
        pl, vol, name, stream, _blk = self.desired()
        self.block_name = name
        if stream and time.time() >= self.stream_fail_until:
            self.set_volume(int(vol))
            idle = self.audio.get("idle-active")
            if self.streaming == stream and idle is False:
                return
            if self.streaming == stream and idle is True:          # the stream dropped
                self.err("live stream dropped — playing the playlist, retrying in 60 s")
                self.stream_fail_until = time.time() + 60
                self.streaming = None
            else:
                self.audio.cmd("loadfile", stream, "replace")
                self.streaming, self.current = stream, ("stream", None)
                self.now = {"kind": "stream", "title": "Live stream", "artist": stream.split("//")[-1][:80],
                            "started": datetime.now().astimezone().isoformat()}
                return
        elif self.streaming:
            self.audio.cmd("stop")
            self.streaming = None
        pinfo = self.cfg.get("playlists", {}).get(str(pl)) if pl is not None else None
        if pinfo and pinfo.get("kind") == "video":
            return self.video_tick(pl, int(vol))
        if self.mv and time.time() < self.mv["until"]:
            return                                    # a mixed-in music video is on screen
        if self.mv:
            self.mv = None
            if self.current and self.current[0] == "video":
                self.current = None
        if pl is None:
            if self.current:
                self.audio.cmd("stop")
                self.current, self.now = None, {}
            return
        self.set_volume(int(vol))
        # A block change lets the current song finish, then the new playlist starts.
        if self.audio.get("idle-active") is False:
            return
        # nothing playing: message due? else next track
        msg = self.pending_message or self.due_message()
        if msg:
            self.pending_message = None
            path = self.cached("message", msg["id"])
            if path:
                self.songs_since[msg["id"]] = 0
                self.play_file("message", msg["id"], path, msg.get("name", "Message"), "")
                return
        # Song + video mix: every Nth item is a music video (full screen, sound to the amp).
        blk = _blk or {}
        share, vpl = int(blk.get("video_share") or 0), blk.get("video_playlist")
        self.mix_n += 1
        if vpl and share and self.mix_n % max(1, round(100 / min(100, share))) == 0:
            vid = self.next_track(vpl)
            if vid is not None:
                return self.start_video(vid, vpl)
        tid = self.next_track(pl)
        if tid is None:
            self.now = {"state": "waiting for music to download"}
            return
        info = self.cfg["tracks"][str(tid)]
        self.play_file("track", tid, self.cached("track", tid), info.get("title", ""), info.get("artist", ""))
        self.now["playlist"] = pl
        for m in self.cfg.get("messages", []):
            self.songs_since[m["id"]] = self.songs_since.get(m["id"], 0) + 1

    def video_tick(self, pl, vol):
        """Music-video mode: the screen plays the video (sound to the amp); mpv only plays messages."""
        self.volume_now = vol
        if self.current and self.current[0] in ("track", "stream"):
            self.audio.cmd("stop")
            self.current, self.streaming = None, None
        if self.current and self.current[0] == "message" and self.audio.get("idle-active") is False:
            return                                    # a message is playing between videos
        if self.current and self.current[0] == "message":
            self.current = None
        if self.mv and time.time() < self.mv["until"]:
            return
        self.mv = None
        msg = self.pending_message or self.due_message()
        if msg and self.cached("message", msg["id"]):
            self.pending_message = None
            self.songs_since[msg["id"]] = 0
            self.set_volume(vol)
            self.play_file("message", msg["id"], self.cached("message", msg["id"]), msg.get("name", "Message"), "")
            return
        tid = self.next_track(pl)
        if tid is None:
            self.now = {"state": "waiting for music videos to download"}
            return
        self.start_video(tid, pl)

    def start_video(self, tid, pl):
        """Put a music video on screen (its sound goes to the amp via the screen's browser)."""
        if self.current and self.current[0] in ("track", "stream"):
            self.audio.cmd("stop")
        info = self.cfg["tracks"][str(tid)]
        self.mv_seq += 1
        path = self.cached("track", tid)
        self.mv = {"id": tid, "key": f"{tid}:{self.mv_seq}", "src": f"track/{path.name}",
                   "until": time.time() + (info.get("duration") or 300) + 20}
        self.current = ("video", tid)
        self.remember(tid, info.get("artist"))
        self.now = {"kind": "video", "id": tid, "title": info.get("title", ""), "artist": info.get("artist", ""),
                    "started": datetime.now().astimezone().isoformat(), "playlist": pl}
        with self.lock:
            self.plays.append({"kind": "track", "track": tid, "message": None, "title": info.get("title", ""),
                               "artist": info.get("artist", ""), "started_at": self.now["started"]})
        for m in self.cfg.get("messages", []):
            self.songs_since[m["id"]] = self.songs_since.get(m["id"], 0) + 1

    def video_ended(self, key):
        if self.mv and self.mv.get("key") == key:
            self.mv["until"] = 0

    def audio_loop(self):
        self.audio.start()
        while True:
            try:
                if not self.audio.alive():
                    self.err("audio engine restarted")
                    self.audio.start()
                    self.volume_now = None
                self.audio_tick()
            except Exception as e:  # noqa: BLE001 — never let the music stop on a bug
                self.err(f"audio: {e}")
            time.sleep(TICK_S)

    # --- screens: which layout is live (takeover > interrupt > campaign > layout) ----------
    def _layout_ok(self, lid):
        return lid is not None and str(lid) in self.cfg.get("layouts", {})

    def _due_interrupt(self, now):
        mins, today = now.hour * 60 + now.minute, now.date()
        for i in self.cfg.get("interrupts", []):
            if i.get("days") and now.weekday() not in i["days"]:
                continue
            if not in_window(mins, i.get("start"), i.get("end")):
                continue
            if i.get("starts_on") and today < date.fromisoformat(i["starts_on"]):
                continue
            if i.get("ends_on") and today > date.fromisoformat(i["ends_on"]):
                continue
            last = self.irq_last.get(i["id"], 0)
            if time.time() - last >= max(1, i.get("every_minutes", 10)) * 60 and self._layout_ok(i["layout"]):
                return i
        return None

    def screen_pick(self):
        """(key, layout_id, interrupt, label): what the screen should show right now."""
        tk = self.state.get("takeover")
        if tk and time.time() < tk.get("until", 0) and self._layout_ok(tk.get("layout")):
            return f"tk:{tk['layout']}:{int(tk['until'])}", tk["layout"], False, "takeover"
        if tk:
            self.state.pop("takeover", None)
            save_json(STATE_DIR / "state.json", self.state)
        now = datetime.now(self.tz())
        if self.irq_live and time.time() < self.irq_live[1]:
            i = self.irq_live[0]
            return f"irq:{i['id']}:{int(self.irq_live[1])}", i["layout"], True, f"interrupt {i['name']}"
        self.irq_live = None
        _pl, _v, _n, _s, blk = self.desired()
        if blk and blk.get("layout") or blk and blk.get("campaign"):
            i = self._due_interrupt(now)
            if i:
                self.irq_last[i["id"]] = time.time()
                self.irq_live = (i, time.time() + max(5, i.get("seconds", 20)))
                return f"irq:{i['id']}:{int(self.irq_live[1])}", i["layout"], True, f"interrupt {i['name']}"
        if blk and blk.get("campaign") and str(blk["campaign"]) in self.cfg.get("campaigns", {}):
            items = [x for x in self.cfg["campaigns"][str(blk["campaign"])] if self._layout_ok(x["layout"])]
            if items:
                cycle = sum(max(5, x["seconds"]) for x in items)
                pos = int(time.time()) % cycle
                for n, x in enumerate(items):
                    pos -= max(5, x["seconds"])
                    if pos < 0:
                        slot = int(time.time()) // cycle
                        return f"cp:{blk['campaign']}:{slot}:{n}", x["layout"], False, f"campaign {blk['campaign']}"
        if blk and self._layout_ok(blk.get("layout")):
            return f"ly:{blk['layout']}", blk["layout"], False, "layout"
        return "off", None, False, "off"

    def screen_state_json(self):
        key, lid, irq, label = self.screen_pick()
        if key != self.screen_key:
            self.screen_key = key
            self.screen_state = label if lid is None else f"{label}: {self.cfg['layouts'][str(lid)]['name']}"
        layout = self.cfg.get("layouts", {}).get(str(lid)) if lid is not None else None
        media = {mid: f"media/{mid}{m.get('ext', '')}" for mid, m in self.cfg.get("media", {}).items()
                 if self.cached("media", int(mid))}
        streams = {}
        if layout:
            for r in layout.get("regions", []):
                for w in r.get("widgets", []):
                    if w["kind"] == "stream" and (w.get("stream") or "").lower().startswith("rtsp"):
                        streams[str(w["id"])] = f"hls/{w['id']}/index.m3u8"
        self.want_rtsp = {wid: w for wid, w in
                          ((str(w["id"]), w) for r in (layout or {}).get("regions", []) for w in r.get("widgets", [])
                           if w["kind"] == "stream" and (w.get("stream") or "").lower().startswith("rtsp"))}
        mv = None
        if self.mv:
            mv = {"key": self.mv["key"], "src": self.mv["src"], "title": self.now.get("title"),
                  "artist": self.now.get("artist"), "volume": (self.volume_now or 0) / 100}
        return {"key": key, "layout": layout, "media": media, "streams": streams, "interrupt": irq, "musicvideo": mv,
                "data": self.widget_data, "nowplaying": {k: self.now.get(k) for k in ("title", "artist")},
                "game": (getattr(self, "game", None) or {}).get("url")}

    def serve_screen(self):
        player = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, body, ctype):
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                path = self.path.split("?", 1)[0].lstrip("/") or "screen.html"
                if path == "state.json":
                    return self._send(200, json.dumps(player.screen_state_json()).encode(), "application/json")
                if path in WEB_FILES:
                    f = CACHE / "web" / path
                elif path.startswith("media/"):
                    f = CACHE / "media" / Path(path).name
                elif path.startswith("track/"):
                    f = CACHE / "track" / Path(path).name
                elif path.startswith("hls/"):
                    f = RUN_DIR / "hls" / Path(path).parent.name / Path(path).name
                else:
                    return self._send(404, b"not found", "text/plain")
                if not f.exists():
                    return self._send(404, b"not cached", "text/plain")
                ctype = {".html": "text/html", ".js": "application/javascript", ".m3u8": "application/vnd.apple.mpegurl",
                         ".ts": "video/mp2t", ".mp4": "video/mp4", ".webm": "video/webm", ".jpg": "image/jpeg",
                         ".jpeg": "image/jpeg", ".png": "image/png", ".gif": "image/gif", ".webp": "image/webp",
                         ".m4v": "video/mp4", ".mov": "video/quicktime"}.get(f.suffix.lower(), "application/octet-stream")
                if f.stat().st_size > 8 * 1024 * 1024:       # big videos: stream with Range support
                    return self._send_file(f, ctype)
                return self._send(200, f.read_bytes(), ctype)

            def _send_file(self, f, ctype):
                size = f.stat().st_size
                start, end = 0, size - 1
                rng = self.headers.get("Range", "")
                if rng.startswith("bytes="):
                    a, _, b = rng[6:].partition("-")
                    start = int(a) if a else max(0, size - int(b or 0))
                    end = int(b) if (a and b) else size - 1
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                else:
                    self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(end - start + 1))
                self.end_headers()
                with open(f, "rb") as fh:
                    fh.seek(start)
                    left = end - start + 1
                    while left > 0:
                        chunk = fh.read(min(1024 * 256, left))
                        if not chunk:
                            break
                        try:
                            self.wfile.write(chunk)
                        except (BrokenPipeError, ConnectionResetError):
                            return
                        left -= len(chunk)

            def do_POST(self):
                if self.path.startswith("/videoended"):
                    try:
                        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                        player.video_ended(body.get("key"))
                    except ValueError:
                        pass
                    return self._send(204, b"", "text/plain")
                if self.path.startswith("/proof"):
                    try:
                        item = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                        with player.lock:
                            player.proofs.append(item)
                            player.proofs = player.proofs[-5000:]
                    except ValueError:
                        pass
                return self._send(204, b"", "text/plain")

        ThreadingHTTPServer(("127.0.0.1", WEB_PORT), H).serve_forever()

    def screen_helpers_loop(self):
        """Camera relays (RTSP -> local HLS for the browser) and screenshots."""
        self.want_rtsp = {}
        last_shot = 0
        while True:
            try:
                want = dict(getattr(self, "want_rtsp", {}))
                for wid, proc in list(self.rtsp.items()):
                    if wid not in want or proc.poll() is not None:
                        proc.terminate()
                        del self.rtsp[wid]
                for wid, w in want.items():
                    if wid not in self.rtsp and shutil.which("ffmpeg"):
                        out = RUN_DIR / "hls" / wid
                        out.mkdir(parents=True, exist_ok=True)
                        self.rtsp[wid] = subprocess.Popen(
                            ["ffmpeg", "-loglevel", "error", "-rtsp_transport", "tcp", "-i", w["stream"], "-an",
                             "-c:v", "copy", "-f", "hls", "-hls_time", "1", "-hls_list_size", "4",
                             "-hls_flags", "delete_segments+omit_endlist", str(out / "index.m3u8")],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                live = time.time() < self.watch_until
                due = time.time() - last_shot >= (SHOT_LIVE_S if live else SHOT_EVERY_S)
                if due or self.shot_now.is_set():
                    self.shot_now.clear()
                    last_shot = time.time()
                    self.screenshot()
            except Exception as e:  # noqa: BLE001
                self.err(f"screen helpers: {e}")
            time.sleep(1)

    def screenshot(self):
        """Grab the HDMI screen (grim, from the kiosk's Wayland session) and send it to WSS."""
        if not shutil.which("grim"):
            return
        uid = os.getuid()
        env = dict(os.environ, XDG_RUNTIME_DIR=os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{uid}"),
                   WAYLAND_DISPLAY=os.environ.get("WAYLAND_DISPLAY", "wayland-0"))
        out = RUN_DIR / "shot.jpg"
        r = subprocess.run(["grim", "-t", "jpeg", "-q", "60", "-s", "0.5", str(out)], env=env,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20)
        if r.returncode == 0 and out.exists():
            req = urllib.request.Request(self.api.server + "/api/vibe/player/screenshot", data=out.read_bytes(),
                                         method="POST", headers={"Authorization": f"Bearer {self.api.token}",
                                                                 "Content-Type": "image/jpeg"})
            urllib.request.urlopen(req, timeout=30).close()

    # --- listen in: send the real audio output to Icecast while someone listens --------------
    def listen_loop(self):
        while True:
            try:
                want = self.listen and time.time() < self.listen.get("until_ts", 0)
                running = self.listen_proc is not None and self.listen_proc.poll() is None
                if want and not running:
                    if not Path("/proc/asound/Loopback").exists():
                        self.err("listen-in unavailable: no audio loopback on this box")
                        self.listen = None
                    else:
                        push = self.listen["push"]
                        tls = ["-tls", "1"] if (":443/" in push or ":8443/" in push) else []   # Icecast TLS source port
                        self.listen_proc = subprocess.Popen(
                            ["ffmpeg", "-loglevel", "error", "-f", "alsa", "-ac", "2", "-ar", "44100",
                             "-i", "hw:Loopback,1,0", "-c:a", "libmp3lame", "-b:a", "96k",
                             "-content_type", "audio/mpeg", *tls, "-f", "mp3", push],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                elif not want and running:
                    self.listen_proc.terminate()
                    self.listen_proc = None
            except Exception as e:  # noqa: BLE001
                self.err(f"listen-in: {e}")
            time.sleep(2)

    # --- sync with WSS
    def sync(self):
        try:
            cfg = self.api.get_json("/api/vibe/player/config")
        except (urllib.error.URLError, OSError, ValueError) as e:
            self.err(f"sync failed (playing from cache): {e}")
            return False
        want = set()
        jobs = []
        for tid, t in cfg.get("tracks", {}).items():
            jobs.append(("track", tid, t["url"], t.get("ext", ".mp3"), t.get("size", 0)))
        for m in cfg.get("messages", []):
            jobs.append(("message", str(m["id"]), m["url"], m.get("ext", ".mp3"), m.get("size", 0)))
        for mid, m in cfg.get("media", {}).items():
            jobs.append(("media", mid, m["url"], m.get("ext", ".jpg"), m.get("size", 0)))
        # Messages and screen media first (small), then music.
        jobs.sort(key=lambda j: {"message": 0, "media": 1, "track": 2}[j[0]])
        missing = [j for j in jobs if not (self.media_path(j[0], j[1], j[3]).exists()
                                           and (not j[4] or self.media_path(j[0], j[1], j[3]).stat().st_size == j[4]))]
        miss_tracks = [j for j in missing if j[0] == "track"]
        bulk = len(miss_tracks) > BULK_FILES or sum(j[4] for j in miss_tracks) > BULK_BYTES
        allowed = None
        if bulk and not self.force_sync and not self.in_download_window(cfg):
            # A big refresh outside the window: get the small things + enough tracks to keep new
            # playlists going now; the rest comes in the venue's download window.
            allowed = {(j[0], j[1]) for j in missing if j[0] != "track"} | {(j[0], j[1]) for j in miss_tracks[:15]}
        self.force_sync = False
        failed = skipped = 0
        for kind, mid, url, ext, size in jobs:
            dest = self.media_path(kind, mid, ext)
            want.add(dest)
            if dest.exists() and (not size or dest.stat().st_size == size):
                continue
            if allowed is not None and (kind, mid) not in allowed:
                skipped += 1
                continue
            if shutil.disk_usage(CACHE).free < 500 * 1024 * 1024:
                self.err("storage nearly full — not all music could be cached")
                break
            try:
                self.api.download(url, dest, size)
            except (urllib.error.URLError, OSError) as e:
                failed += 1
                if failed <= 3:
                    self.err(f"download {kind} {mid}: {e}")
            if not self.cfg:          # fresh install: start playing as soon as the first files land
                self.cfg = cfg
        self.pending_downloads = skipped + failed
        # Remove files no longer used — only once everything new has arrived, so a refresh never
        # leaves a playlist short while its new tracks are still downloading.
        for d in ("track", "message", "media") if not (skipped or failed) else ():
            for f in (CACHE / d).iterdir():
                if f not in want and not f.name.endswith(".part"):
                    f.unlink(missing_ok=True)
        self.cfg = cfg
        save_json(STATE_DIR / "config.json", cfg)
        self.sync_web()
        self.sync_widgets()
        log.info("synced config %s (%d tracks, %d failed)", cfg.get("version"), len(cfg.get("tracks", {})), failed)
        return True

    def in_download_window(self, cfg=None):
        site = (cfg or self.cfg).get("site", {})
        a, b = site.get("download_start") or "06:00", site.get("download_end") or "10:00"
        now = datetime.now(self.tz())
        return in_window(now.hour * 60 + now.minute, a, b)

    def sync_web(self, force=False):
        """The screen renderer files (cached so the screen works offline)."""
        stamp = CACHE / "web" / ".version"
        if not force and stamp.exists() and stamp.read_text() == VERSION and all((CACHE / "web" / f).exists() for f in WEB_FILES):
            return
        try:
            for f in WEB_FILES:
                self.api.download(f"/api/vibe/player/web/{f}", CACHE / "web" / f)
            stamp.write_text(VERSION)
        except (urllib.error.URLError, OSError) as e:
            self.err(f"screen files: {e}")

    def sync_widgets(self):
        try:
            self.widget_data = self.api.get_json("/api/vibe/player/widgets").get("widgets", {})
            save_json(STATE_DIR / "widgets.json", self.widget_data)
        except (urllib.error.URLError, OSError, ValueError):
            pass   # keep showing the last weather/news

    def widgets_loop(self):
        while True:
            time.sleep(600)
            self.sync_widgets()

    def sync_loop(self):
        while True:
            self.sync()
            self.wake_sync.wait(SYNC_S)
            self.wake_sync.clear()

    # --- heartbeat + commands
    def status(self):
        try:
            self.screen_state_json()      # refresh the screen label even if the browser isn't polling
        except Exception:  # noqa: BLE001
            pass
        tracks = self.cfg.get("tracks", {})
        cached = sum(1 for t in tracks if self.cached("track", int(t)))
        du = shutil.disk_usage(CACHE)
        ov = self.state.get("override")
        state = "playing" if self.now.get("title") else (self.now.get("state") or ("silent" if self.current is None else "idle"))
        return {"state": state, "now_playing": {k: self.now.get(k) for k in ("kind", "id", "title", "artist", "started")},
                "volume": self.volume_now, "block": self.block_name,
                "override": (f"{ov.get('name')} until {datetime.fromtimestamp(ov['until']).strftime('%H:%M')}" if ov else None),
                "screen": self.screen_state, "config_version": self.cfg.get("version"),
                "streaming": self.streaming, "listening": bool(self.listen_proc and self.listen_proc.poll() is None),
                "takeover": bool(self.state.get("takeover")),
                "game": bool(getattr(self, "game", None)),
                "downloads_pending": self.pending_downloads,
                "cache": {"tracks": cached, "of": len(tracks), "free_gb": round(du.free / 1e9, 1)},
                "cpu_temp": cpu_temp(), "errors": list(self.errors), "uptime": int(time.monotonic())}

    def run_command(self, c):
        kind, args = c.get("kind"), c.get("args") or {}
        if kind == "skip":
            if self.mv:
                self.mv["until"] = 0
            self.audio.cmd("stop")
            return "skipped"
        if kind == "volume":
            _pl, _v, _n, _l, blk = self.desired()
            self.state["manual_volume"] = {"volume": int(args.get("volume", 50)), "block": (blk or {}).get("id")}
            save_json(STATE_DIR / "state.json", self.state)
            return f"volume {args.get('volume')}"
        if kind == "override":
            pl = self.cfg.get("playlists", {}).get(str(args.get("playlist")), {})
            self.state["override"] = {"playlist": args.get("playlist"), "name": pl.get("name", "playlist"),
                                      "until": time.time() + float(args.get("hours", 2)) * 3600}
            save_json(STATE_DIR / "state.json", self.state)
            self.wake_sync.set()          # the override playlist may need downloading
            self.audio.cmd("stop")
            return "override on"
        if kind == "clear_override":
            self.state.pop("override", None)
            save_json(STATE_DIR / "state.json", self.state)
            self.audio.cmd("stop")
            return "back to schedule"
        if kind == "message":
            m = next((x for x in self.cfg.get("messages", []) if x["id"] == args.get("message")), None)
            if not m:
                return "message not on this player yet"
            self.pending_message = m
            if self.mv:
                self.mv["until"] = 0
            self.audio.cmd("stop")
            return "playing message"
        if kind == "takeover":
            lid = args.get("layout")
            if str(lid) not in self.cfg.get("layouts", {}):
                self.wake_sync.set()
                return "layout not on this player yet — syncing"
            self.state["takeover"] = {"layout": lid, "until": time.time() + float(args.get("minutes", 10)) * 60}
            save_json(STATE_DIR / "state.json", self.state)
            return "screen takeover on"
        if kind == "clear_takeover":
            self.state.pop("takeover", None)
            save_json(STATE_DIR / "state.json", self.state)
            return "takeover ended"
        if kind == "screenshot":
            self.shot_now.set()
            return "screenshot requested"
        if kind == "clip":                    # quiz music round: N seconds of a song, then back to the music
            tid, secs = int(args["track"]), max(2, min(120, int(args.get("secs", 8))))
            path = CACHE / "track" / f"{tid}{args.get('ext') or '.mp3'}"
            if not path.exists():
                path.parent.mkdir(parents=True, exist_ok=True)
                self.api.download(args["url"], path)
            self.clip_until = time.time() + secs + 0.5
            self.audio.cmd("loadfile", str(path), "replace")
            self.audio.set("pause", False)
            start = float(args.get("start") or 0)
            if start:
                time.sleep(0.4)
                try:
                    self.audio.set("time-pos", start)
                except Exception:  # noqa: BLE001
                    pass
            self.current = ("clip", tid)
            self.now = {"kind": "clip", "id": None, "title": "Quiz clip", "artist": "",
                        "started": datetime.now().astimezone().isoformat()}
            return f"playing {secs}s clip"
        if kind == "sync":
            self.force_sync = True       # "Sync now": download everything, window or not
            self.wake_sync.set()
            return "syncing"
        if kind == "restart":
            threading.Timer(2, lambda: os._exit(0)).start()
            return "restarting"
        if kind == "reboot":
            threading.Timer(2, lambda: subprocess.call(["sudo", "-n", "/usr/bin/systemctl", "reboot"])).start()
            return "rebooting"
        return f"unknown command {kind}"

    def self_update(self, latest):
        try:
            with self.api._req("/api/vibe/player/agent", timeout=60) as r:
                code = r.read()
            compile(code, "weesvibe-player.py", "exec")   # never install a broken file
            me = Path(__file__).resolve()
            tmp = me.with_suffix(".new")
            tmp.write_bytes(code)
            os.replace(tmp, me)
            log.info("updated to %s, restarting", latest)
            os._exit(0)
        except Exception as e:  # noqa: BLE001
            self.err(f"self-update failed: {e}")

    def heartbeat_loop(self):
        while True:
            try:
                with self.lock:
                    batch = list(self.plays)
                if batch:
                    self.api.post_json("/api/vibe/player/plays", {"plays": batch})
                    with self.lock:
                        self.plays = self.plays[len(batch):]
                save_json(STATE_DIR / "plays.json", self.plays)
                save_json(STATE_DIR / "history.json", self.history)
                with self.lock:
                    pb = list(self.proofs)
                if pb:
                    self.api.post_json("/api/vibe/player/proof", {"items": pb})
                    with self.lock:
                        self.proofs = self.proofs[len(pb):]
                save_json(STATE_DIR / "proofs.json", self.proofs)
                reply = self.api.post_json("/api/vibe/player/heartbeat", {"version": VERSION, "status": self.status()})
                for c in reply.get("commands", []):
                    try:
                        res, ok = self.run_command(c), True
                    except Exception as e:  # noqa: BLE001
                        res, ok = str(e), False
                    self.api.post_json("/api/vibe/player/ack", {"id": c["id"], "ok": ok, "result": res})
                lst = reply.get("listen")
                if lst and lst.get("push"):
                    until = datetime.fromisoformat(lst["until"]).timestamp() if lst.get("until") else time.time() + 300
                    self.listen = {"push": lst["push"], "until_ts": until}
                else:
                    self.listen = None
                self.game = reply.get("game") or None          # a live game takes over the screen
                wu = reply.get("watch_until")
                self.watch_until = datetime.fromisoformat(wu).timestamp() if wu else 0
                if reply.get("version") and reply["version"] != self.cfg.get("version"):
                    self.wake_sync.set()
                latest = reply.get("agent_version")
                if latest and latest != VERSION:
                    self.self_update(latest)   # restarts; the new version re-fetches the screen files
            except (urllib.error.URLError, OSError, ValueError) as e:
                save_json(STATE_DIR / "plays.json", self.plays)
                self.err(f"can't reach WSS (playing offline): {e}")
            time.sleep(3 if getattr(self, "game", None) else HEARTBEAT_S)   # quick to start/stop during games

    def run(self):
        for target in (self.sync_loop, self.heartbeat_loop, self.serve_screen, self.screen_helpers_loop,
                       self.listen_loop, self.widgets_loop):
            threading.Thread(target=target, daemon=True).start()
        self.audio_loop()


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    conf = load_json(CONF_FILE, None)
    if not conf or not conf.get("token"):
        sys.exit(f"WEESvibe: missing {CONF_FILE} (server + token)")
    if not shutil.which("mpv"):
        sys.exit("WEESvibe: mpv is not installed")
    Player(conf).run()


if __name__ == "__main__":
    main()
