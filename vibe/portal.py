"""vibe-live.wees.uk: the WEESvibe customer front door — a WEES-branded landing + sign-in page — and the
host routing that keeps customers on that domain inside WEESvibe (the WSS portal never shows there)."""
from django.conf import settings
from django.contrib.auth import views as auth_views
from django.shortcuts import redirect, render

VIBE_HOSTS = tuple(h.strip().lower() for h in getattr(settings, "VIBE_PORTAL_HOSTS", "vibe-live.wees.uk").split(",") if h.strip())
# What a vibe-live visitor can reach. Everything else on that host goes to /vibe/ (or the sign-in page).
OPEN = ("/static/", "/api/vibe/", "/login/code/", "/logout/", "/favicon")
SIGNED_IN = ("/vibe/", "/account/")


def is_vibe_host(request):
    return request.get_host().split(":")[0].lower() in VIBE_HOSTS


class VibeLogin(auth_views.LoginView):
    """Same sign-in as WSS (incl. two-factor codes), WEESvibe-branded, lands on /vibe/."""
    template_name = "vibe/portal_login.html"
    redirect_authenticated_user = True

    def get_default_redirect_url(self):
        return "/vibe/"

    def get_redirect_url(self):
        url = super().get_redirect_url()
        return url if url.startswith("/vibe/") else ""

    def form_valid(self, form):
        user = form.get_user()
        if getattr(user, "totp_on", False):
            from accounts.views import start_code_step
            return start_code_step(self.request, user, self.get_redirect_url() or "/vibe/")
        return super().form_valid(form)


def landing(request):
    if request.user.is_authenticated:
        return redirect("/vibe/")
    resp = VibeLogin.as_view()(request)
    return resp.render() if hasattr(resp, "render") and not getattr(resp, "is_rendered", True) else resp


class VibeHostMiddleware:
    """On vibe-live.wees.uk: "/" and "/login/" are the WEESvibe sign-in page; signed-in people get WEESvibe only."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if not is_vibe_host(request):
            return self.get_response(request)
        path = request.path
        if path in ("/", "/login/", "/login"):
            return landing(request)
        if path.startswith(OPEN):
            return self.get_response(request)
        if path.startswith(SIGNED_IN):
            if not request.user.is_authenticated:
                return redirect(f"/?next={path}")
            return self.get_response(request)
        return redirect("/vibe/" if request.user.is_authenticated else "/")
