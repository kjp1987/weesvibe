"""WEESvibe player API — called by the Raspberry Pi players with their own bearer token.

GET  /api/vibe/player/config          full offline config (schedule, playlists, media URLs)
POST /api/vibe/player/heartbeat       {status:{...}} -> {commands:[...], version}
POST /api/vibe/player/ack             {id, ok, result}
POST /api/vibe/player/plays           {plays:[{kind, track, message, title, artist, started_at}]}
GET  /api/vibe/media/<kind>/<id>      track | message | slide file (only media in that player's config)
GET  /api/vibe/install.sh?token=...   one-line installer for a new box
GET  /api/vibe/player/agent           the player program itself (for install + self-update)
"""
import json
import os
from datetime import timedelta
from pathlib import Path

from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from . import core
from .models import Command, Layout, MediaItem, Message, Play, Player, ScreenPlay, Track, Widget

PLAYER_DIR = Path(__file__).resolve().parent / "player"
AGENT_FILE = PLAYER_DIR / "weesvibe-player.py"
AGENT_VERSION = "1.4.0"
WEB_DIR = PLAYER_DIR / "web"
WEB_FILES = ("screen.html", "screen.js", "hls.min.js")


def _token(request):
    auth = request.META.get("HTTP_AUTHORIZATION", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return request.GET.get("token", "").strip()


def _player(request):
    tok = _token(request)
    if not tok:
        return None
    return Player.objects.select_related("site", "site__group").filter(token=tok).first()


def _base(request):
    return f"{request.scheme}://{request.get_host()}"


def _client_ip(request):
    fwd = request.META.get("HTTP_X_FORWARDED_FOR", "")
    return (fwd.split(",")[0].strip() if fwd else request.META.get("REMOTE_ADDR")) or None


def _json(request):
    try:
        return json.loads(request.body or b"{}")
    except ValueError:
        return {}


@csrf_exempt
@require_GET
def config(request):
    p = _player(request)
    if p is None:
        return JsonResponse({"error": "bad token"}, status=401)
    lic = getattr(p.site.group, "vibe_licence", None) if p.site.group_id else None
    if lic is not None and not lic.usable:
        # keeps playing its offline cache; just no new content until the licence is renewed
        return JsonResponse({"error": "licence", "detail": f"WEESvibe licence {lic.state_label.lower()}"}, status=402)
    return JsonResponse(core.player_config(p, _base(request)))


@csrf_exempt
@require_POST
def heartbeat(request):
    p = _player(request)
    if p is None:
        return JsonResponse({"error": "bad token"}, status=401)
    body = _json(request)
    st = body.get("status") or {}
    if isinstance(st, dict):
        p.status = st
    p.version = str(body.get("version") or p.version)[:40]
    p.ip = _client_ip(request)
    p.last_seen = timezone.now()
    p.save(update_fields=["status", "version", "ip", "last_seen"])
    # Anything still "sent" after 10 minutes never got acked: send it again.
    stale = timezone.now() - timedelta(minutes=10)
    p.commands.filter(status="sent", created_at__lt=stale, done_at__isnull=True).update(status="queued")
    cmds = list(p.commands.filter(status="queued").order_by("created_at")[:20])
    Command.objects.filter(pk__in=[c.pk for c in cmds]).update(status="sent")
    now = timezone.now()
    listen = core.listen_info(p) if p.listen_until and p.listen_until > now else None
    from .games import heartbeat_game
    game = heartbeat_game(p, st if isinstance(st, dict) else {}, _base(request))
    return JsonResponse({
        "game": game,
        "commands": [{"id": c.pk, "kind": c.kind, "args": c.args} for c in cmds],
        "version": core.config_version(p, _base(request)),
        "agent_version": AGENT_VERSION,
        "listen": {"push": listen["push"], "until": p.listen_until.isoformat()} if listen else None,
        "watch_until": p.watch_until.isoformat() if p.watch_until and p.watch_until > now else None,
    })


@csrf_exempt
@require_POST
def ack(request):
    p = _player(request)
    if p is None:
        return JsonResponse({"error": "bad token"}, status=401)
    body = _json(request)
    n = p.commands.filter(pk=body.get("id")).update(
        status="done" if body.get("ok", True) else "failed",
        result=str(body.get("result", ""))[:255], done_at=timezone.now())
    return JsonResponse({"ok": bool(n)})


@csrf_exempt
@require_POST
def plays(request):
    p = _player(request)
    if p is None:
        return JsonResponse({"error": "bad token"}, status=401)
    saved = 0
    for row in (_json(request).get("plays") or [])[:500]:
        when = parse_datetime(str(row.get("started_at", ""))) or timezone.now()
        track = Track.objects.filter(pk=row.get("track")).first() if row.get("track") else None
        msg = Message.objects.filter(pk=row.get("message"), group=p.site.group).first() if row.get("message") else None
        Play.objects.create(player=p, kind="message" if msg else "music", track=track, message=msg,
                            title=str(row.get("title", ""))[:300], artist=str(row.get("artist", ""))[:300],
                            started_at=when)
        saved += 1
    return JsonResponse({"saved": saved})


@csrf_exempt
@require_GET
def media(request, kind, pk):
    p = _player(request)
    if p is None:
        return JsonResponse({"error": "bad token"}, status=401)
    model = {"track": Track, "message": Message, "media": MediaItem}.get(kind)
    obj = model.objects.filter(pk=pk).first() if model else None
    if obj is None or not core.player_may_fetch(p, kind, obj):
        raise Http404
    if kind == "track":
        path = obj.path
        if not os.path.isfile(path):
            raise Http404("track file not on the server")
        return FileResponse(open(path, "rb"), as_attachment=False, filename=os.path.basename(path))
    f = obj.audio if kind == "message" else obj.file
    try:
        return FileResponse(f.open("rb"), filename=os.path.basename(f.name))
    except (OSError, ValueError):
        raise Http404


@csrf_exempt
@require_GET
def agent(request):
    if _player(request) is None:
        return JsonResponse({"error": "bad token"}, status=401)
    return FileResponse(open(AGENT_FILE, "rb"), content_type="text/x-python", filename="weesvibe-player.py")


@csrf_exempt
@require_GET
def install(request):
    p = _player(request)
    if p is None:
        return HttpResponse("echo 'WEESvibe: invalid or missing token'; exit 1\n", status=401,
                            content_type="text/x-shellscript")
    script = (PLAYER_DIR / "install.sh").read_text()
    script = script.replace("__SERVER__", _base(request)).replace("__TOKEN__", p.token)
    return HttpResponse(script, content_type="text/x-shellscript")


@csrf_exempt
@require_GET
def widgets(request):
    """Live data for the venue's weather + RSS widgets (the box polls this every 10 minutes)."""
    p = _player(request)
    if p is None:
        return JsonResponse({"error": "bad token"}, status=401)
    return JsonResponse({"widgets": core.widget_data(p.site)})


@csrf_exempt
@require_POST
def screenshot(request):
    """The box uploads a JPEG of its screen (raw body or multipart 'file')."""
    from django.core.files.base import ContentFile
    p = _player(request)
    if p is None:
        return JsonResponse({"error": "bad token"}, status=401)
    data = request.FILES["file"].read() if "file" in request.FILES else request.body
    if not data or len(data) > 5 * 1024 * 1024:
        return JsonResponse({"error": "no image or too big"}, status=400)
    if p.screenshot:
        p.screenshot.delete(save=False)
    p.screenshot.save(f"player-{p.pk}.jpg", ContentFile(data), save=False)
    p.screenshot_at = timezone.now()
    p.save(update_fields=["screenshot", "screenshot_at"])
    return JsonResponse({"ok": True})


@csrf_exempt
@require_POST
def proof(request):
    """Proof of play for the screens: what showed, when, for how long."""
    p = _player(request)
    if p is None:
        return JsonResponse({"error": "bad token"}, status=401)
    g = p.site.group_id
    rows = []
    for r in (_json(request).get("items") or [])[:1000]:
        when = parse_datetime(str(r.get("started_at", "")))
        if not when:
            continue
        rows.append(ScreenPlay(
            player=p, started_at=when, seconds=max(0, int(r.get("seconds") or 0)),
            layout=Layout.objects.filter(pk=r.get("layout"), group_id=g).first() if r.get("layout") else None,
            widget=Widget.objects.filter(pk=r.get("widget"), region__layout__group_id=g).first() if r.get("widget") else None,
            media=MediaItem.objects.filter(pk=r.get("media"), group_id=g).first() if r.get("media") else None,
            label=str(r.get("label", ""))[:200], interrupt=bool(r.get("interrupt"))))
    ScreenPlay.objects.bulk_create(rows)
    return JsonResponse({"saved": len(rows)})


@csrf_exempt
@require_GET
def web(request, name):
    """The screen renderer files the box caches and runs in its kiosk browser."""
    if _player(request) is None:
        return JsonResponse({"error": "bad token"}, status=401)
    if name not in WEB_FILES:
        raise Http404
    ctype = {"html": "text/html", "js": "application/javascript"}[name.rsplit(".", 1)[-1]]
    return FileResponse(open(WEB_DIR / name, "rb"), content_type=ctype)
