"""Who can see and do what in WEESvibe.

Levels: WEES staff (every organisation; pick one to drill into) → organisation admin (their org, incl.
users) → manager (content: music, adverts, screens, schedules) → staff (day-to-day controls only).
Any non-admin can be limited to specific venues. Every vibe view is wrapped by `gate` (see urls.py),
which attaches `request.vibe` and enforces the capability its URL needs."""
from functools import wraps

from django.core.exceptions import PermissionDenied
from django.db.models import Q

from accounts.scoping import scope, sees_all

RANK = {"staff": 1, "manager": 2, "admin": 3, "wees": 4}

# URL name -> capability needed. "view" = any WEESvibe user. "edit" = manager+, "venues"/"users" = admin+.
NEEDS = {
    # venues, players, users
    "site_new": "venues", "site_edit": "venues", "player_new": "venues", "player_token": "venues",
    "player_delete": "venues", "users": "users", "user_edit": "users", "user_new": "users",
    "orgs": "wees", "licences": "wees", "licence_edit": "wees", "licence_sync": "wees", "licence": "users",
    # content editing
    "playlist_new": "edit", "playlist_rebuild": "edit", "playlist_delete": "edit", "playlist_remove_track": "edit",
    "playlist_add": "edit", "playlist_order": "edit", "message_new": "edit", "message_delete": "edit",
    "media_delete": "edit", "layout_regions": "edit", "layout_delete": "edit", "campaign_new": "edit",
    "interrupt_new": "edit", "advert_toggle": "edit", "stream_delete": "edit", "schedule_delete": "edit",
    "playlist_import": "edit", "playlist_idea_build": "edit", "playlist_resync": "edit",
    "quiz_pack": "edit", "game_new": "edit", "game_start": "control", "run": "control", "ticketbook_new": "edit",
}
# Pages anyone can view, but whose POST changes content (manager+).
EDIT_ON_POST = {"site", "playlist", "playlists", "message_edit", "media", "layouts", "layout", "campaign",
                "interrupt_edit", "adverts", "streams", "blocked", "game", "quiz_builder"}


class Access:
    def __init__(self, request):
        u = request.user
        self.user = u
        self.wees = sees_all(u)
        try:
            acc = u.vibe_access if not self.wees else None
        except Exception:  # noqa: BLE001 — no VibeAccess row
            acc = None
        if self.wees:
            self.role = "wees"
        elif acc:
            self.role = acc.role
        else:
            self.role = "admin" if u.can_manage else "staff"
        self.site_ids = None
        if acc and acc.role != "admin":
            ids = set(acc.sites.values_list("pk", flat=True))
            self.site_ids = ids or None
        org = request.session.get("vibe_org") if self.wees else u.org_id
        self.org_id = int(org) if org else None

    def can(self, cap):
        need = {"view": "staff", "control": "staff", "edit": "manager", "venues": "admin", "users": "admin",
                "wees": "wees"}.get(cap, "wees")
        return RANK[self.role] >= RANK[need]

    @property
    def can_edit(self):
        return self.can("edit")

    @property
    def can_venues(self):
        return self.can("venues")

    @property
    def can_users(self):
        return self.can("users")

    @property
    def org(self):
        if not self.org_id:
            return None
        from hosts.models import HostGroup
        return HostGroup.objects.filter(pk=self.org_id).first()

    @property
    def licence(self):
        """The current org's WEESvibe licence (None for WEES looking at all organisations)."""
        if not hasattr(self, "_lic"):
            from .licence import licence_for
            self._lic = licence_for(self.org) if self.org_id else None
        return self._lic

    def has_feature(self, feature):
        if self.wees and not self.org_id:
            return True
        lic = self.licence
        return True if lic is None else lic.has(feature)

    @property
    def vibe_only(self):
        return not self.wees and list(getattr(self.user, "menus", None) or []) == ["vibe"]

    @property
    def org_choices(self):
        """WEES staff's organisation switcher: every org (WEESvibe-licensed ones first)."""
        if not self.wees:
            return []
        from accounts.scoping import visible_groups
        gs = list(visible_groups(self.user).order_by("name"))
        return sorted(gs, key=lambda g: ("vibe" not in (g.modules or []), g.name))

    @property
    def role_label(self):
        return {"wees": "WEES", "admin": "Org admin", "manager": "Manager", "staff": "Staff"}[self.role]


def access_for(user):
    """The Access set on this user by `gate` for the current request (a safe default otherwise)."""
    a = getattr(user, "_vibe", None)
    if a is None:
        class _R:
            session = {}
        _R.user = user
        a = Access(_R)
    return a


def vscope(user, qs, path=None):
    """scope() + the organisation picked in the WEES switcher + venue limits (for venue-based paths).
    `path` is the ORM path to the org, e.g. "group", "site__group", "player__site__group"."""
    qs = scope(user, qs, path)
    a = access_for(user)
    p = path or "group"
    if isinstance(p, (list, tuple)):
        p = p[0]
    if a.org_id:
        qs = qs.filter(**{f"{p}_id": a.org_id})
    if a.site_ids is not None and p.endswith("__group"):
        qs = qs.filter(**{f"{p[:-len('__group')]}_id__in": a.site_ids})
    return qs


def org_filter(user, qs, field="group"):
    """For org-owned content lists that also include WEES-wide rows (group = NULL)."""
    a = access_for(user)
    if a.org_id:
        return qs.filter(Q(**{f"{field}_id": a.org_id}) | Q(**{f"{field}__isnull": True}))
    return qs


def gate(view, name):
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return view(request, *args, **kwargs)     # login_required on the view redirects
        a = Access(request)
        request.vibe = a
        request.user._vibe = a
        need = NEEDS.get(name, "view")
        if request.method == "POST" and name in EDIT_ON_POST and need == "view":
            need = "edit"
        if not a.can(need):
            raise PermissionDenied("Your WEESvibe role doesn't allow this.")
        from .licence import FEATURES, feature_for
        feat = feature_for(name, request)
        if feat and not a.has_feature(feat):
            from django.shortcuts import render
            return render(request, "vibe/upgrade.html", {"feature": FEATURES.get(feat, feat),
                                                         "licence": a.licence}, status=402)
        return view(request, *args, **kwargs)
    return wrapped
