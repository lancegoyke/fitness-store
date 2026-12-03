"""Views for the MCP connector's OAuth server (#754).

Thin subclasses of django-oauth-toolkit's views that add the three things the
library leaves to us: the feature flag (404 when off), the rollout allowlist
(before consent), and the project's rules for registration and audience.
Token, revoke and the metadata views are the library's own, wrapped only in
``gated`` below.
"""

import functools
import json
from urllib.parse import urlsplit

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.db import transaction
from django.db.models import Q
from django.http import Http404
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.shortcuts import redirect
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.csrf import csrf_exempt
from oauth2_provider.compat import login_not_required
from oauth2_provider.exceptions import OAuthToolkitError
from oauth2_provider.models import get_access_token_model
from oauth2_provider.models import get_application_model
from oauth2_provider.models import get_grant_model
from oauth2_provider.models import get_refresh_token_model
from oauth2_provider.views import AuthorizationView
from oauth2_provider.views import DynamicClientRegistrationManagementView
from oauth2_provider.views import DynamicClientRegistrationView
from oauth2_provider.views import OAuthProtectedResourceMetadataView
from oauthlib.oauth2.rfc6749.errors import InvalidRequestError

from .access import SCOPE
from .access import canonical_resource
from .access import connector_enabled
from .access import public_base_url
from .access import resource_url
from .access import user_is_allowed
from .registration import registration_rate_limited
from .registration import validate_registration


def gated(view):
    """Wrap a view function so it answers 404 while the connector is off.

    ``functools.wraps`` copies the library's ``csrf_exempt`` /
    ``login_not_required`` markers along, so wrapping never changes CSRF
    behaviour: token and revoke stay exempt, nothing else gains an exemption.
    """

    @functools.wraps(view)
    def wrapper(request, *args, **kwargs):
        if not connector_enabled():
            raise Http404("Not found")
        return view(request, *args, **kwargs)

    return wrapper


class GateMixin:
    """Class-based equivalent of ``gated`` for views we subclass."""

    def dispatch(self, request, *args, **kwargs):
        if not connector_enabled():
            raise Http404("Not found")
        return super().dispatch(request, *args, **kwargs)


# --- discovery ---------------------------------------------------------------


@method_decorator(login_not_required, name="dispatch")
class ProtectedResourceMetadataView(OAuthProtectedResourceMetadataView):
    """RFC 9728 document for ``/meso/mcp``, built from ``MESO_MCP_PUBLIC_URL``.

    Served at the root form and at ``/.well-known/oauth-protected-resource/meso/mcp``;
    any other path suffix is a different resource and answers 404.
    """

    def get_resource(self, request):
        return resource_url()

    def get_authorization_servers(self, request):
        return [public_base_url()]

    def get_scopes_supported(self):
        return [SCOPE]

    def get(self, request, *args, **kwargs):
        suffix = kwargs.get("resource_path")
        if suffix is not None and "/" + suffix.strip("/") != "/meso/mcp":
            raise Http404("Unknown resource")
        return super().get(request, *args, **kwargs)


# --- registration ------------------------------------------------------------


def _check_registration_body(request):
    """Validate (and normalise) a registration body; an error response or None."""
    try:
        data = json.loads(request.body)
    except (ValueError, UnicodeDecodeError):
        return None  # let the library produce its own invalid_client_metadata
    if not isinstance(data, dict):
        return None
    problem = validate_registration(data)
    if problem:
        code, description = problem
        return JsonResponse(
            {"error": code, "error_description": description}, status=400
        )
    request._body = json.dumps(data).encode()
    return None


@method_decorator(csrf_exempt, name="dispatch")
@method_decorator(login_not_required, name="dispatch")
class RegistrationView(GateMixin, DynamicClientRegistrationView):
    """Anonymous DCR, narrowed: allowed redirect URIs, public clients, rate limit."""

    def post(self, request, *args, **kwargs):
        if registration_rate_limited(request):
            response = JsonResponse(
                {
                    "error": "temporarily_unavailable",
                    "error_description": "Too many registrations from this address; try again later.",
                },
                status=429,
            )
            response["Retry-After"] = "3600"
            return response
        rejected = _check_registration_body(request)
        if rejected is not None:
            return rejected
        return super().post(request, *args, **kwargs)


@method_decorator(csrf_exempt, name="dispatch")
@method_decorator(login_not_required, name="dispatch")
class RegistrationManagementView(GateMixin, DynamicClientRegistrationManagementView):
    """RFC 7592 management; an update may not smuggle in a forbidden redirect URI."""

    def put(self, request, client_id, *args, **kwargs):
        rejected = _check_registration_body(request)
        if rejected is not None:
            return rejected
        return super().put(request, client_id, *args, **kwargs)


# --- authorize + consent -----------------------------------------------------


@method_decorator(login_not_required, name="dispatch")
class ConnectorAuthorizationView(GateMixin, AuthorizationView):
    """The authorize endpoint with our gates in front of the library's flow.

    Before anything else: flag off is a 404, and a signed-in user who is not on
    the allowlist gets a plain "not enabled" page (GET and POST alike, so a
    forged POST cannot mint a code). Anonymous users fall through to the
    library, which redirects to login and back with the full query string.

    Two request rewrites keep the flow honest:

    - ``approval_prompt`` is dropped, so a client cannot ask for ``auto`` and
      skip the consent screen for a user who approved it before;
    - ``resource`` (RFC 8707) is pinned to our resource URL: a request naming
      another resource is refused, and a missing or tampered one on the consent
      POST becomes ours, so every code, and every token minted from it, is
      audience-bound to ``/meso/mcp``.
    """

    template_name = "meso/connector/authorize.html"

    def dispatch(self, request, *args, **kwargs):
        if connector_enabled() and request.user.is_authenticated:
            if not user_is_allowed(request.user):
                return render(request, "meso/connector/not_enabled.html", status=403)
        return super().dispatch(request, *args, **kwargs)

    def _pin_resource(self, request):
        if request.method == "GET":
            query = request.GET.copy()
            query.pop("approval_prompt", None)
            for supplied in query.getlist("resource"):
                if canonical_resource(supplied) is None:
                    return render(
                        request,
                        "meso/connector/authorize.html",
                        {
                            "error": {
                                "error": "invalid_target",
                                "description": (
                                    "This connector only issues access for the "
                                    "Meso templates endpoint."
                                ),
                            }
                        },
                        status=400,
                    )
            query.setlist("resource", [resource_url()])
            request.GET = query
        elif request.method == "POST":
            body = request.POST.copy()
            body.setlist("resource", [resource_url()])
            request.POST = body
        return None

    def _refuse_non_s256(self, request):
        """Refuse a non-S256 PKCE method before the consent screen opens.

        The library's own refusal of ``plain`` only fires after the click.
        """
        try:
            _scopes, credentials = self.validate_authorization_request(request)
        except OAuthToolkitError:
            return None  # the library renders its own error for this
        if credentials.get("code_challenge_method") == "S256":
            return None
        error = OAuthToolkitError(
            error=InvalidRequestError(
                description='Unsupported code_challenge_method; use "S256".',
                state=credentials.get("state"),
            ),
            redirect_uri=credentials["redirect_uri"],
        )
        application = get_application_model().objects.get(
            client_id=credentials["client_id"]
        )
        return self.error_response(error, application)

    def get(self, request, *args, **kwargs):
        refused = self._pin_resource(request) or self._refuse_non_s256(request)
        return refused or super().get(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        self._pin_resource(request)
        return super().post(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["account_email"] = self.request.user.email
        ctx["redirect_host"] = urlsplit(ctx.get("redirect_uri") or "").netloc
        return ctx


# --- Connected apps ----------------------------------------------------------


def connected_apps_for(user):
    """The apps ``user`` has authorised, one dict per app, newest activity first.

    An app is connected while the user holds a live refresh token or an
    unexpired access token for it. ``first_authorised`` is the oldest token the
    user still has for the app; ``last_used`` is the newest access token issued
    (every refresh mints one), which is the closest thing to "last used" the
    library records: it does not stamp tokens when they are presented.
    """
    now = timezone.now()
    Application = get_application_model()
    AccessToken = get_access_token_model()
    RefreshToken = get_refresh_token_model()
    apps = Application.objects.filter(
        Q(refreshtoken__user=user, refreshtoken__revoked__isnull=True)
        | Q(accesstoken__user=user, accesstoken__expires__gt=now)
    ).distinct()
    rows = []
    for app in apps:
        access = list(
            AccessToken.objects.filter(user=user, application=app).values_list(
                "created", flat=True
            )
        )
        refresh = list(
            RefreshToken.objects.filter(user=user, application=app).values_list(
                "created", flat=True
            )
        )
        stamps = access + refresh
        rows.append(
            {
                "client_id": app.client_id,
                "name": app.name or "Unnamed app",
                "first_authorised": min(stamps) if stamps else None,
                "last_used": max(access) if access else None,
            }
        )
    rows.sort(key=lambda r: r["last_used"] or r["first_authorised"], reverse=True)
    return rows


class ConnectedAppsView(GateMixin, LoginRequiredMixin, View):
    """``/meso/settings/connected-apps/``: the signed-in user's authorised apps."""

    def get(self, request):
        return render(
            request,
            "meso/connector/connected_apps.html",
            {"apps": connected_apps_for(request.user), "active": "settings"},
        )


class ConnectedAppRevokeView(GateMixin, LoginRequiredMixin, View):
    """POST-only: remove this user's tokens and grants for one app (nobody else's)."""

    def post(self, request, client_id):
        Application = get_application_model()
        app = get_object_or_404(Application, client_id=client_id)
        mine = {"user": request.user, "application": app}
        AccessToken = get_access_token_model()
        RefreshToken = get_refresh_token_model()
        Grant = get_grant_model()
        with transaction.atomic():
            has_any = (
                AccessToken.objects.filter(**mine).exists()
                or RefreshToken.objects.filter(**mine).exists()
                or Grant.objects.filter(**mine).exists()
            )
            if not has_any:
                raise Http404("Not connected")
            RefreshToken.objects.filter(**mine).delete()
            AccessToken.objects.filter(**mine).delete()
            Grant.objects.filter(**mine).delete()
        messages.success(request, f"Disconnected {app.name or 'the app'}.")
        return redirect(reverse("meso_connector:connected_apps"))


__all__ = [
    "ConnectedAppRevokeView",
    "ConnectedAppsView",
    "ConnectorAuthorizationView",
    "ProtectedResourceMetadataView",
    "RegistrationManagementView",
    "RegistrationView",
    "gated",
]
