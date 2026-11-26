"""WEESvibe licence pages: WEES sets each organisation's plan + limits (pushed to the licence server);
an organisation sees its own licence and usage."""
import json

from django import forms
from django.contrib import messages as flash
from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from accounts.scoping import visible_groups

from . import licence as L
from .access import access_for
from .models import VibeLicence


@login_required
def my_licence(request):
    a = access_for(request.user)
    org = a.org
    lic = L.licence_for(org) if org else None
    return render(request, "vibe/licence.html", {
        "org": org, "lic": lic, "use": L.usage(org) if org else None,
        "features": [(k, v, lic.has(k) if lic else True) for k, v in L.FEATURES.items()],
        "plans": L.PLANS})


@login_required
def licences(request):
    rows = []
    for g in visible_groups(request.user).order_by("name"):
        lic = VibeLicence.objects.filter(group=g).first()
        if lic is None and "vibe" not in (g.modules or []):
            continue
        rows.append({"g": g, "lic": lic, "use": L.usage(g)})
    others = [g for g in visible_groups(request.user).order_by("name") if g.pk not in {r["g"].pk for r in rows}]
    return render(request, "vibe/licences.html", {"rows": rows, "others": others,
                                                  "server": L.server_enabled()})


class LicenceForm(forms.ModelForm):
    plan = forms.ChoiceField(choices=[(k, v["name"]) for k, v in L.PLANS.items()])
    features = forms.MultipleChoiceField(choices=list(L.FEATURES.items()), widget=forms.CheckboxSelectMultiple,
                                         required=False, help_text="Ticked = included. Picking a plan fills these in.")

    class Meta:
        model = VibeLicence
        fields = ["plan", "features", "max_venues", "max_players", "status", "expires_at", "notes"]
        widgets = {"expires_at": forms.DateInput(attrs={"type": "date"})}
        labels = {"max_venues": "Venues (0 = unlimited)", "max_players": "Players / zones (0 = unlimited)",
                  "expires_at": "Renews / expires on"}


@login_required
def licence_edit(request, group_pk):
    from hosts.models import HostGroup
    g = get_object_or_404(visible_groups(request.user), pk=group_pk)
    lic = VibeLicence.objects.filter(group=g).first() or VibeLicence(
        group=g, plan="complete", features=L.PLANS["complete"]["features"], max_venues=1, max_players=2)
    form = LicenceForm(request.POST or None, instance=lic)
    if request.method == "POST" and form.is_valid():
        lic = form.save(commit=False)
        lic.group = g
        lic.save()
        # WEESvibe shows in the customer's menu while they have an active licence
        mods = list(g.modules or [])
        want = lic.status == VibeLicence.ACTIVE
        if want != ("vibe" in mods):
            mods = [m for m in mods if m != "vibe"] + (["vibe"] if want else [])
            try:
                from licensing.orgs import set_modules
                set_modules(g, mods)
            except Exception:  # noqa: BLE001
                HostGroup.objects.filter(pk=g.pk).update(modules=mods)
        flash.success(request, f"{g.name}: {lic.plan_name} — {L.push(lic)}.")
        return redirect("vibe:licences")
    return render(request, "vibe/licence_form.html", {"form": form, "g": g, "lic": lic, "use": L.usage(g),
                                                      "plans_json": json.dumps(L.PLANS),
                                                      "limits_json": json.dumps(L.DEFAULT_LIMITS)})


@login_required
@require_POST
def licence_sync(request):
    try:
        n = L.sync_from_server()
        flash.success(request, f"Synced from the licence server ({n} changed).")
    except Exception as e:  # noqa: BLE001
        flash.error(request, f"Couldn't sync: {e}")
    return redirect("vibe:licences")
