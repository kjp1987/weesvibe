"""WEESvibe licences: a product of its own ("weesvibe") on the WEES licence server.

Each customer organisation has one WEESvibe licence: a plan (a bundle of features) plus limits on
venues and players (zones). WEES sets it on the Licences page; it is pushed to the licence server
(customer = the org's licence customer id) and pulled back every morning, so a change made on the
licence server itself also lands here. The local copy (VibeLicence) is what WEESvibe enforces, so it
keeps working if the licence server is unreachable.

Enforcement:
  * pages for a feature the plan doesn't include show an "upgrade" page (gate in access.py);
  * adding a venue / player beyond the limit is refused;
  * a suspended or expired licence (after GRACE_DAYS) stops the venue boxes getting new content —
    they keep playing what they already have offline, so music never cuts out mid-shift.
"""
import logging
from datetime import timedelta

from django.utils import timezone

log = logging.getLogger(__name__)

PRODUCT = "weesvibe"
GRACE_DAYS = 14
TRIAL_DAYS = 30

FEATURES = {
    "music": "Background music & playlists",
    "messages": "Audio messages & announcements",
    "videos": "Music videos",
    "screens": "Screens, signage & adverts",
    "streams": "Live radio & video streams",
    "live": "Listen-in & watch live",
    "games": "Games (bingo, wheel, quiz…)",
}
PLANS = {
    "music": {"name": "WEESvibe Music", "features": ["music", "messages"]},
    "plus": {"name": "WEESvibe Plus", "features": ["music", "messages", "videos", "screens"]},
    "complete": {"name": "WEESvibe Complete", "features": list(FEATURES)},
    "trial": {"name": "Trial", "features": list(FEATURES)},
}
DEFAULT_LIMITS = {"music": (1, 2), "plus": (3, 6), "complete": (0, 0), "trial": (1, 2)}   # (venues, players); 0 = unlimited

# URL name -> feature it needs (anything not listed needs only "music").
URL_FEATURE = {
    "layouts": "screens", "layout": "screens", "layout_regions": "screens", "layout_delete": "screens",
    "layout_preview": "screens", "campaign_new": "screens", "campaign": "screens", "interrupt_new": "screens",
    "interrupt_edit": "screens", "media": "screens", "media_delete": "screens", "adverts": "screens",
    "advert_toggle": "screens", "proof": "screens", "proof_all": "screens",
    "streams": "streams", "stream_delete": "streams",
    "live": "live", "shot": "live", "shot_file": "live",
    "messages": "messages", "message_new": "messages", "message_edit": "messages", "message_delete": "messages",
}
GAME_PREFIX = "game"          # game*, ticketbook*, bingo* URL names need "games"


def feature_for(name, request=None):
    if not name:
        return None
    if name.startswith(("game", "ticketbook", "tickets", "bingo", "wheel", "quiz", "draw", "run")):
        return "games"
    if name == "library" and request is not None and request.GET.get("kind") == "video":
        return "videos"
    return URL_FEATURE.get(name)


def licence_for(org):
    """The org's licence (a trial is started the first time an org without one uses WEESvibe)."""
    from .models import VibeLicence
    if org is None:
        return None
    lic = VibeLicence.objects.filter(group=org).first()
    if lic is None:
        lic = VibeLicence.objects.create(group=org, plan="trial", features=PLANS["trial"]["features"],
                                         max_venues=DEFAULT_LIMITS["trial"][0], max_players=DEFAULT_LIMITS["trial"][1],
                                         expires_at=timezone.now() + timedelta(days=TRIAL_DAYS))
    return lic


def usage(org):
    from .models import Player, Site
    return {"venues": Site.objects.filter(group=org).count(), "players": Player.objects.filter(site__group=org).count()}


def can_add(org, what):
    """(ok, message) for adding a venue/player to this org."""
    lic = licence_for(org)
    if lic is None:
        return True, ""
    if not lic.usable:
        return False, f"The WEESvibe licence is {lic.state_label.lower()} — contact WEES to renew."
    cap = lic.max_venues if what == "venues" else lic.max_players
    used = usage(org)[what]
    if cap and used >= cap:
        noun = "venues" if what == "venues" else "players (zones)"
        return False, f"Your {lic.plan_name} licence allows {cap} {noun} and you have {used}. Contact WEES to add more."
    return True, ""


# --- licence server -------------------------------------------------------------------------------

def _server():
    from licensing import orgs
    return orgs


def server_enabled():
    try:
        return _server().enabled()
    except Exception:  # noqa: BLE001
        return False


def ensure_product():
    o = _server()
    product = {
        "id": PRODUCT, "name": "WEESvibe",
        "description": "Venue background music, music videos, messages, screens, streams and games.",
        "features": [{"key": k, "name": v} for k, v in FEATURES.items()],
        "limits": [{"key": "venues", "name": "Venues"}, {"key": "players", "name": "Players (zones)"}],
        "lease_days": 30,
        "plans": [{"id": pid, "name": p["name"], "model": "subscription", "max_activations": 0,
                   "entitlements": {"features": p["features"],
                                    "limits": {"venues": DEFAULT_LIMITS[pid][0], "players": DEFAULT_LIMITS[pid][1]}}}
                  for pid, p in PLANS.items() if pid != "trial"],
    }
    try:
        return o._call("POST", "products", product)
    except o.LicenseAdminError:
        try:
            return o._call("PUT", f"products/{PRODUCT}", product)
        except o.LicenseAdminError as e:
            if "Expecting value" in str(e):        # server's PUT reply isn't JSON; the update still applies
                return None
            raise


def _find(cid):
    o = _server()
    rows = o._call("GET", "licenses") or []
    lics = rows if isinstance(rows, list) else (rows.get("licenses") or [])
    for lic in lics:
        if lic.get("product") == PRODUCT and lic.get("customer_id") == cid:
            return lic
    return None


def push(lic):
    """Create/refresh this org's weesvibe licence on the licence server. Returns a short status."""
    if not server_enabled():
        return "saved here (licence server not configured)"
    o = _server()
    try:
        ensure_product()
        cid = o.ensure_customer(lic.group)
        body = {"entitlements": {"features": lic.features,
                                 "limits": {"venues": lic.max_venues, "players": lic.max_players}},
                "status": "active" if lic.status == "active" else "suspended",
                "expires_at": lic.expires_at.isoformat() if lic.expires_at else None}
        existing = _find(cid)
        if existing:
            o._call("PATCH", f"licenses/{existing['id']}", body)
            lic.license_id = str(existing["id"])
        else:
            made = o._call("POST", "licenses", {"product": PRODUCT, "customer_id": cid,
                                                "plan": lic.plan if lic.plan in PLANS and lic.plan != "trial" else "complete",
                                                **body}) or {}
            lic.license_id = str(made.get("id") or made.get("license", {}).get("id") or "")
        lic.synced_at = timezone.now()
        lic.save(update_fields=["license_id", "synced_at"])
        return "saved and sent to the licence server"
    except o.LicenseAdminError as e:
        log.warning("weesvibe licence push for %s failed: %s", lic.group, e)
        return f"saved here, but the licence server said: {e}"


def sync_from_server():
    """Pull every weesvibe licence from the licence server into VibeLicence. Returns how many changed."""
    if not server_enabled():
        return 0
    from hosts.models import HostGroup
    from .models import VibeLicence
    o = _server()
    rows = o._call("GET", "licenses") or []
    lics = rows if isinstance(rows, list) else (rows.get("licenses") or [])
    n = 0
    for row in lics:
        if row.get("product") != PRODUCT:
            continue
        org = HostGroup.objects.filter(license_customer_id=row.get("customer_id")).first()
        if not org:
            continue
        ent = row.get("entitlements") or {}
        lim = ent.get("limits") or {}
        lic, _ = VibeLicence.objects.get_or_create(group=org)
        new = {"features": [f for f in FEATURES if f in (ent.get("features") or [])],
               "max_venues": int(lim.get("venues") or 0), "max_players": int(lim.get("players") or 0),
               "status": "active" if row.get("status") == "active" else "suspended",
               "license_id": str(row.get("id") or "")}
        if row.get("plan") in PLANS:
            new["plan"] = row["plan"]
        exp = row.get("expires_at")
        if exp:
            from django.utils.dateparse import parse_datetime
            new["expires_at"] = parse_datetime(exp)
        changed = any(getattr(lic, k) != v for k, v in new.items())
        for k, v in new.items():
            setattr(lic, k, v)
        lic.synced_at = timezone.now()
        lic.save()
        n += changed
    return n
