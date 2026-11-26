"""WEESvibe: the WEES view of every organisation (and the switcher to drill into one), and the
organisation admin's user manager."""
from django import forms
from django.contrib import messages as flash
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from accounts.scoping import visible_groups

from .access import access_for
from .models import Player, Site, VibeAccess
from .views import site_summary


# --- organisations (WEES) --------------------------------------------------------------------

@login_required
def orgs(request):
    """Every customer with WEESvibe: venues, players online, alerts — then open one."""
    groups = visible_groups(request.user).annotate(nsites=Count("vibe_sites")).order_by("name")
    rows = []
    for g in groups:
        sites = list(Site.objects.filter(group=g).prefetch_related("players", "schedules__playlist"))
        sums = [site_summary(s) for s in sites]
        rows.append({"g": g, "venues": len(sites), "licensed": "vibe" in (g.modules or []),
                     "players": sum(s["total"] for s in sums), "online": sum(s["online"] for s in sums),
                     "alerts": sum(1 for s in sums if s["alerts"]),
                     "users": VibeAccess.objects.filter(user__org=g).count()})
    rows.sort(key=lambda r: (-r["venues"], r["g"].name))
    return render(request, "vibe/orgs.html", {"rows": rows})


@login_required
@require_POST
def org_switch(request):
    """WEES staff: look at one organisation (or all)."""
    if not access_for(request.user).wees:
        raise PermissionDenied
    org = request.POST.get("org") or None
    if org and not visible_groups(request.user).filter(pk=org).exists():
        raise PermissionDenied
    request.session["vibe_org"] = int(org) if org else None
    nxt = request.POST.get("next") or "/vibe/"
    return redirect(nxt if nxt.startswith("/vibe/") else "/vibe/")


# --- users (organisation admins + WEES) -----------------------------------------------------------

def _org_for_users(request):
    a = access_for(request.user)
    org = a.org
    if org is None:
        flash.error(request, "Pick an organisation first (top of the menu), then manage its users.")
    return org


class UserForm(forms.Form):
    first_name = forms.CharField(label="First name", max_length=150)
    last_name = forms.CharField(label="Last name", max_length=150, required=False)
    email = forms.EmailField(label="Email (they sign in with this)")
    role = forms.ChoiceField(choices=VibeAccess.ROLES, widget=forms.RadioSelect, initial=VibeAccess.STAFF)
    sites = forms.ModelMultipleChoiceField(queryset=Site.objects.none(), required=False,
                                           widget=forms.CheckboxSelectMultiple,
                                           label="Venues (none ticked = all venues)")
    password = forms.CharField(label="Password", required=False, widget=forms.PasswordInput(render_value=False),
                               help_text="Set a password for a new user, or leave blank to keep the current one.")
    active = forms.BooleanField(label="Account active", required=False, initial=True)

    def __init__(self, *a, org=None, editing=None, **kw):
        super().__init__(*a, **kw)
        self.org, self.editing = org, editing
        self.fields["sites"].queryset = Site.objects.filter(group=org).order_by("name")
        if editing is None:
            self.fields["password"].required = True

    def clean_email(self):
        e = self.cleaned_data["email"].strip().lower()
        U = get_user_model()
        clash = U.objects.filter(Q(username__iexact=e) | Q(email__iexact=e))
        if self.editing is not None:
            clash = clash.exclude(pk=self.editing.pk)
        if clash.exists():
            raise ValidationError("Someone already uses that email.")
        return e

    def clean_password(self):
        p = self.cleaned_data.get("password")
        if p:
            validate_password(p)
        return p


@login_required
def users(request):
    org = _org_for_users(request)
    rows = []
    if org:
        rows = (VibeAccess.objects.filter(user__org=org).select_related("user").prefetch_related("sites")
                .order_by("role", "user__first_name"))
    return render(request, "vibe/users.html", {"rows": rows, "org": org})


@login_required
def user_edit(request, pk=None):
    org = _org_for_users(request)
    if not org:
        return redirect("vibe:users")
    acc = get_object_or_404(VibeAccess.objects.select_related("user"), pk=pk, user__org=org) if pk else None
    me = access_for(request.user)
    initial = {}
    if acc:
        u = acc.user
        initial = {"first_name": u.first_name, "last_name": u.last_name, "email": u.email or u.username,
                   "role": acc.role, "sites": acc.sites.all(), "active": u.is_active}
    form = UserForm(request.POST or None, org=org, editing=acc.user if acc else None, initial=initial)
    if request.method == "POST" and request.POST.get("delete") and acc:
        if acc.user_id == request.user.pk:
            flash.error(request, "You can't remove yourself.")
        else:
            acc.user.delete()
            flash.success(request, "User removed.")
        return redirect("vibe:users")
    if request.method == "POST" and form.is_valid():
        d = form.cleaned_data
        if acc and acc.user_id == request.user.pk and d["role"] != VibeAccess.ADMIN and not me.wees:
            flash.error(request, "You can't take away your own admin role.")
            return redirect("vibe:user_edit", acc.pk)
        U = get_user_model()
        u = acc.user if acc else U(username=d["email"], org=org)
        u.username, u.email = d["email"], d["email"]
        u.first_name, u.last_name = d["first_name"], d["last_name"]
        u.is_active = d["active"] or (acc is None)
        u.org = org
        u.role = U.Role.VIEWER                     # WSS-wide: viewer; WEESvibe rights come from VibeAccess
        u.menus = ["vibe"]                          # they only get the WEESvibe module
        if d["password"]:
            u.set_password(d["password"])
        u.save()
        acc = acc or VibeAccess(user=u)
        acc.role = d["role"]
        acc.save()
        acc.sites.set(d["sites"] if d["role"] != VibeAccess.ADMIN else [])
        flash.success(request, f"Saved {u.get_full_name() or u.username}.")
        return redirect("vibe:users")
    return render(request, "vibe/user_form.html", {"form": form, "acc": acc, "org": org})
