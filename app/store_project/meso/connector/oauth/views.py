"""Views for the MCP connector's OAuth server (#754).

Thin subclasses of django-oauth-toolkit's views that add what the library
leaves to us: the feature flag (404 when off, before CSRF), the rollout
allowlist (before consent), and the project's rules for registration, redirect
URIs and audience. Token and revoke are the library's own views.
"""

import functools
import json
from urllib.parse import urlsplit

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.db import transaction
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
from django.views.decorators.csrf import csrf_protect
from oauth2_provider.compat import login_not_required
from oauth2_provider.exceptions import OAuthToolkitError
from oauth2_provider.models import get_access_token_model
from oauth2_provider.models import get_application_model
from oauth2_provider.models import get_grant_model
from oauth2_provider.models import get_refresh_token_model
from oauth2_provider.views import AuthorizationView
from oauth2_provider.views import DynamicClientRegistrationView
from oauth2_provider.views import OAuthProtectedResourceMetadataView
from oauth2_provider.views import OAuthServerMetadataView
from oauthlib.oauth2.rfc6749.errors import InvalidRequestError

from store_project.meso.models import ConnectorAuthorisation
from store_project.ratelimit import warn_past_limit

from .access import SCOPE
from .access import canonical_resource
from .access import connector_enabled
from .access import public_base_url
from .access import resource_url
from .access import user_is_allowed
from .registration import redirect_uri_allowed
from .registration import registration_rate_limited
from .registration import stored_redirect_uris_error
from .registration import validate_registration

MAX_REGISTRATION_BODY = 16 * 1024


def _carries_nul(request):
    """True when the path, query string or body carries a NUL byte.

    Postgres refuses text containing NUL (``DataError``) and the OAuth library
    looks parameters up without Django forms (which would reject them), so an
    unchecked ``client_id=abc%00`` became a 500. Form bodies are checked through
    ``request.POST``, the same mapping the library reads its parameters from;
    JSON bodies (registration) are checked raw, escape included.
    """
    nul = "\x00"
    if nul in request.path:
        return True
    if any(nul in k or nul in v for k, vs in request.GET.lists() for v in vs):
        return True
    content_type = request.content_type or ""
    if content_type == "application/json":
        body = request.body.lower()
        return b"\x00" in body or b"\\u0000" in body
    if content_type in ("application/x-www-form-urlencoded", "multipart/form-data"):
        return any(nul in k or nul in v for k, vs in request.POST.lists() for v in vs)
    return False


SUPPORTED_GRANTS = frozenset({"authorization_code", "refresh_token"})


def _unsupported_grant(request):
    """True for a token POST naming a grant type we do not support.

    The library's ``TokenView.post`` reads ``request.POST["device_code"]``
    unguarded when ``grant_type`` is the device-code URN, so that grant without
    a ``device_code`` was a 500. Only the grants in ``OAUTH2_PROVIDER`` are
    supported; a missing ``grant_type`` is left to the library (400).
    """
    if request.method != "POST":
        return False
    grant = request.POST.get("grant_type")
    return grant is not None and grant not in SUPPORTED_GRANTS


def note_refusal(request, what):
    """Count a refused credential for the caller's address; log a flood of them.

    Deliberately never answers 429. Claude's servers share addresses between
    coaches, so a block would let one user shut out others. Even replacing only
    refusals would: an expired access token must get its 401, because that is
    what makes Claude refresh. Codes and tokens are too long to guess.
    """
    warn_past_limit(
        request,
        f"meso:mcp:refused:{what}",
        settings.MESO_MCP_REFUSALS_LOGGED_PER_MINUTE,
        60,
    )


def gated(
    view, *, csrf=False, refuse_nul=False, supported_grants_only=False, watch=None
):
    """Wrap a view function so it answers 404 while the connector is off.

    The wrapper is ``csrf_exempt`` so Django's CSRF middleware (which runs
    before any view code) never gets to answer 403 for a disabled route. With
    ``csrf=True`` the inner view is wrapped in ``csrf_protect``, i.e. CSRF is
    enforced after the flag check, for views that need it. Views that are exempt
    anyway (token, revoke, registration) pass ``csrf=False`` and keep their own
    exemption: ``functools.wraps`` copies the library's markers across.

    ``refuse_nul=True`` (the OAuth endpoints) answers 400 ``invalid_request``
    for a request carrying a NUL byte; see ``_carries_nul``.

    ``supported_grants_only=True`` (the token endpoint) answers 400
    ``unsupported_grant_type`` for any other grant; see ``_unsupported_grant``.

    ``watch="name"`` counts refused (4xx) requests; see ``note_refusal``.
    """
    inner = csrf_protect(view) if csrf else view

    def answer(request, *args, **kwargs):
        if refuse_nul and _carries_nul(request):
            return JsonResponse(
                {
                    "error": "invalid_request",
                    "error_description": "Request contains a NUL byte.",
                },
                status=400,
            )
        if supported_grants_only and _unsupported_grant(request):
            return JsonResponse(
                {
                    "error": "unsupported_grant_type",
                    "error_description": "Only authorization_code and refresh_token are supported.",
                },
                status=400,
            )
        return inner(request, *args, **kwargs)

    @functools.wraps(view)
    def wrapper(request, *args, **kwargs):
        if not connector_enabled():
            raise Http404("Not found")
        response = answer(request, *args, **kwargs)
        if watch and 400 <= response.status_code < 500:
            note_refusal(request, watch)
        return response

    wrapper.csrf_exempt = True
    # A disabled route must 404, not be 301-redirected to its slash twin first
    # (CommonMiddleware runs before the view and would never reach the gate).
    wrapper.should_append_slash = False
    return wrapper


def error_page(request, status, code, description):
    """A plain error page (never a redirect) for requests we refuse outright."""
    return render(
        request,
        "meso/connector/authorize.html",
        {"error": {"error": code, "description": description}},
        status=status,
    )


# --- discovery ---------------------------------------------------------------


class AuthorizationServerMetadataView(OAuthServerMetadataView):
    """RFC 8414 document; CIMD is deferred so that field is not advertised."""

    def get(self, request, *args, **kwargs):
        response = super().get(request, *args, **kwargs)
        document = json.loads(response.content)
        document.pop("client_id_metadata_document_supported", None)
        fresh = JsonResponse(document)
        fresh["Access-Control-Allow-Origin"] = "*"
        return fresh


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


def _registration_error(code, description, status=400):
    return JsonResponse(
        {"error": code, "error_description": description}, status=status
    )


def _check_registration_body(request):
    """Validate and normalise a registration body.

    Returns ``(response, submitted_redirect_count)``; ``response`` is an error
    to send, else None. Anything unparseable is refused here: the library's own
    parser would otherwise see it (and ``RecursionError`` is not caught there).
    """
    declared = request.headers.get("content-length") or "0"
    if not declared.isdigit() or int(declared) > MAX_REGISTRATION_BODY:
        return _registration_error(
            "invalid_client_metadata", "Request body too large.", 413
        ), 0
    raw = request.body
    if len(raw) > MAX_REGISTRATION_BODY:
        return _registration_error(
            "invalid_client_metadata", "Request body too large.", 413
        ), 0
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        data = None
    if not isinstance(data, dict):
        return _registration_error(
            "invalid_client_metadata", "Request body must be a JSON object."
        ), 0
    problem = validate_registration(data)
    if problem:
        return _registration_error(*problem), 0
    try:
        request._body = json.dumps(data).encode()
    except RecursionError:
        return _registration_error(
            "invalid_client_metadata", "Request body too deeply nested."
        ), 0
    return None, len(data["redirect_uris"])


@method_decorator(csrf_exempt, name="dispatch")
@method_decorator(login_not_required, name="dispatch")
class RegistrationView(DynamicClientRegistrationView):
    """Anonymous DCR, narrowed: allowed redirect URIs, public clients, rate limit.

    After the library saves the client, what it *stored* is re-validated (split
    the way the library will split it); on any mismatch the whole registration
    rolls back and no row remains.
    """

    def post(self, request, *args, **kwargs):
        rejected, submitted = _check_registration_body(request)
        if rejected is not None:
            return rejected
        # Counted only once the body is acceptable: Claude's servers share
        # addresses, and junk must not use up other coaches' registrations.
        if registration_rate_limited(request):
            response = _registration_error(
                "temporarily_unavailable",
                "Too many registrations from this address; try again later.",
                429,
            )
            response["Retry-After"] = "3600"
            return response
        with transaction.atomic():
            response = super().post(request, *args, **kwargs)
            if response.status_code != 201:
                return response
            client_id = json.loads(response.content)["client_id"]
            application = get_application_model().objects.get(client_id=client_id)
            problem = stored_redirect_uris_error(application, submitted)
            if problem:
                transaction.set_rollback(True)
                return _registration_error("invalid_redirect_uri", problem)
        return response


@method_decorator(csrf_exempt, name="dispatch")
@method_decorator(login_not_required, name="dispatch")
class RegistrationManagementStub(View):
    """The management URL, kept only so the library can reverse its name.

    Every registration response carries ``registration_client_uri`` built from
    ``oauth2_provider:dcr-register-management``, so the name must exist; the
    RFC 7592 behaviour behind it is not offered (404 for every method).
    """

    def dispatch(self, request, *args, **kwargs):
        raise Http404("Not found")


# --- authorize + consent -----------------------------------------------------


@method_decorator(login_not_required, name="dispatch")
class ConnectorAuthorisationView(AuthorizationView):
    """The authorize endpoint with our gates in front of the library's flow.

    Flag off is handled by ``gated`` in the URLconf. Then, for a signed-in user:
    not on the allowlist gets a plain "not enabled" page (GET and POST alike, so
    a forged POST cannot mint a code); an application with ``skip_authorization``
    is refused (the library would auto-approve it on GET); a ``redirect_uri``
    that fails our own rules is refused whatever the client registered (the
    library matches against a ``split()`` of one stored string). Anonymous users
    fall through to the library, which redirects to login and back.

    Two request rewrites keep the flow honest:

    - ``approval_prompt`` is dropped, so a client cannot ask for ``auto`` and
      skip the consent screen for a user who approved it before;
    - ``resource`` (RFC 8707) is pinned to our resource URL: a request naming
      another resource is refused, and a missing or tampered one on the consent
      POST becomes ours, so every code, and every token minted from it, is
      audience-bound to ``/meso/mcp``.
    """

    template_name = "meso/connector/authorize.html"
    http_method_names = ["get", "post"]

    def dispatch(self, request, *args, **kwargs):
        if connector_enabled() and request.user.is_authenticated:
            if not user_is_allowed(request.user):
                return render(request, "meso/connector/not_enabled.html", status=403)
            refused = self._refuse_unsafe_client(request)
            if refused is not None:
                return refused
        return super().dispatch(request, *args, **kwargs)

    def _refuse_unsafe_client(self, request):
        params = request.POST if request.method == "POST" else request.GET
        application = (
            get_application_model()
            .objects.filter(client_id=params.get("client_id", ""))
            .first()
        )
        if application is not None and application.skip_authorization:
            return error_page(
                request,
                403,
                "access_denied",
                "This application cannot be authorised here.",
            )
        redirect_uri = params.get("redirect_uri")
        if redirect_uri:
            uris = [redirect_uri]
        elif application is not None:
            uris = application.redirect_uris.split()
        else:
            uris = []
        if any(not redirect_uri_allowed(uri) for uri in uris):
            return error_page(
                request,
                400,
                "invalid_request",
                "The redirect address for this request is not allowed.",
            )
        return None

    def _pin_resource(self, request):
        # Whatever the method, a client never gets to skip the consent screen.
        query = request.GET.copy()
        query.pop("approval_prompt", None)
        request.GET = query
        body = request.POST.copy()
        body.pop("approval_prompt", None)
        request.POST = body
        if request.method == "GET":
            query = request.GET.copy()
            for supplied in query.getlist("resource"):
                if canonical_resource(supplied) is None:
                    return error_page(
                        request,
                        400,
                        "invalid_target",
                        "This connector only issues access for the Meso templates endpoint.",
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
        """Approve (or cancel) inside one transaction that locks the client first.

        Locking the ``Application`` row means a prune cannot delete the client
        between the check and the grant and ``ConnectorAuthorisation`` writes
        (both would otherwise fail on a foreign key, or leave a grant for a
        client that is going away). A client that is already gone is a plain
        error page.
        """
        self._pin_resource(request)
        with transaction.atomic():
            application = (
                get_application_model()
                .objects.select_for_update()
                .filter(client_id=request.POST.get("client_id", ""))
                .first()
            )
            if application is None:
                return error_page(
                    request,
                    400,
                    "invalid_request",
                    "This application is no longer registered. Start again from Claude.",
                )
            return super().post(request, *args, **kwargs)

    def form_valid(self, form):
        """Record the authorisation in the same transaction as the code.

        A redirect carrying ``code=`` means consent was approved and a grant
        was written; any other outcome (Cancel, an error) rolls nothing in.
        """
        with transaction.atomic():
            response = super().form_valid(form)
            query = urlsplit(response.headers.get("Location", "")).query
            if form.cleaned_data.get("allow") and "code=" in query:
                now = timezone.now()
                application = get_application_model().objects.get(
                    client_id=form.cleaned_data["client_id"]
                )
                row, created = (
                    ConnectorAuthorisation.objects.select_for_update().get_or_create(
                        application=application,
                        user=self.request.user,
                        defaults={
                            "first_authorised_at": now,
                            "last_authorised_at": now,
                            "valid_from": now,
                        },
                    )
                )
                if not created:
                    row.last_authorised_at = now
                    fields = ["last_authorised_at"]
                    if row.revoked_at is not None:
                        # A new connection: tokens from the old one stay dead.
                        row.valid_from = now
                        row.revoked_at = None
                        fields += ["valid_from", "revoked_at"]
                    row.save(update_fields=fields)
        return response

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["account_email"] = self.request.user.email
        ctx["redirect_host"] = urlsplit(ctx.get("redirect_uri") or "").netloc
        return ctx


# --- Connected apps ----------------------------------------------------------


def connected_apps_for(user):
    """The apps ``user`` has a live connection to, newest activity first.

    One row per unrevoked ``ConnectorAuthorisation``; ``first_authorised`` comes
    from it (it survives token pruning). ``last_used`` is the newest access token
    issued since the connection opened (every refresh mints one), the closest
    thing to "last used" the library records: it does not stamp tokens when
    presented.
    """
    AccessToken = get_access_token_model()
    rows = []
    live = ConnectorAuthorisation.objects.filter(
        user=user, revoked_at__isnull=True
    ).select_related("application")
    for record in live:
        issued = list(
            AccessToken.objects.filter(
                user=user,
                application=record.application,
                created__gte=record.valid_from,
            ).values_list("created", flat=True)
        )
        rows.append(
            {
                "client_id": record.application.client_id,
                "name": record.application.name or "Unnamed app",
                "first_authorised": record.first_authorised_at,
                "last_used": max(issued) if issued else record.last_authorised_at,
            }
        )
    rows.sort(key=lambda r: r["last_used"], reverse=True)
    return rows


class ConnectedAppsView(LoginRequiredMixin, View):
    """``/meso/settings/connected-apps/``: the signed-in user's authorised apps."""

    def get(self, request):
        return render(
            request,
            "meso/connector/connected_apps.html",
            {"apps": connected_apps_for(request.user), "active": "settings"},
        )


class ConnectedAppRevokeView(LoginRequiredMixin, View):
    """POST-only: remove this user's access for one app (nobody else's).

    One transaction. Grants go first so a code exchange racing this revoke
    cannot issue tokens afterwards (``ConnectorValidator`` locks the grant);
    then refresh tokens and access tokens. The authorisation row is kept with
    ``revoked_at`` set (it is what ``authenticate_request`` and the validator
    check, and what stops the prune sweep deleting the client).
    """

    def post(self, request, client_id):
        app = get_object_or_404(get_application_model(), client_id=client_id)
        mine = {"user": request.user, "application": app}
        with transaction.atomic():
            record = (
                ConnectorAuthorisation.objects.select_for_update()
                .filter(revoked_at__isnull=True, **mine)
                .first()
            )
            if record is None:
                raise Http404("Not connected")
            record.revoked_at = timezone.now()
            record.save(update_fields=["revoked_at"])
            get_grant_model().objects.filter(**mine).delete()
            get_refresh_token_model().objects.filter(**mine).delete()
            get_access_token_model().objects.filter(**mine).delete()
        messages.success(request, f"Disconnected {app.name or 'the app'}.")
        return redirect(reverse("meso_connector:connected_apps"))
