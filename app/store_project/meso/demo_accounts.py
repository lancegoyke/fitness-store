"""What a public-demo account may not do, and when one counts as opened.

The public demo (``sandbox.py``) signs an anonymous visitor in as a throwaway
coach. The rest of the site only asks "is this request signed in?", so without
the checks here a demo visitor could do things meant for people who created an
account. :class:`DemoAccountMiddleware` decides, for a demo session:

* **Outside** ``/meso/``, anything that changes state is refused unless its view
  is in :data:`OPEN_POSTS`, so a view added later is refused until someone
  decides otherwise. :data:`REFUSED_PAGES` are refused for reading too.
* **Under** ``/accounts/``, every page is refused, read or write, unless it is in
  :data:`OPEN_ACCOUNT_VIEWS`. Those pages send mail to the address typed into
  them, and an address plus a password would turn the demo account into an
  ordinary one that never met the sign-up checks. Connecting a Google login is
  refused by ``users.adapters.SocialAccountAdapter`` instead, because its
  callback also serves ordinary Google sign-in.
* **Inside** ``/meso/``, which is the demo itself, views are open except
  :data:`REFUSED_MESO_VIEWS` and those that check ``is_sandbox`` themselves.
  ``tests/test_demo_decisions.py`` lists every one that accepts a POST and fails
  when a new one has no decision.

The middleware also notes when a demo is first used after the page it opens on,
which is what gives it its full lifetime (``sandbox.mark_opened``).
"""

from django.conf import settings
from django.contrib import messages
from django.http import JsonResponse
from django.shortcuts import redirect

from . import sandbox
from .connector.oauth.access import connector_enabled

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

#: Account pages an anonymous visitor can use as well: signing in or up, leaving,
#: following a mailed link to reset a real account's password or confirm its
#: address. Asking for a reset is not here: the demo's own address gets no mail.
OPEN_ACCOUNT_VIEWS = frozenset(
    {
        "account_confirm_email",
        "account_email_verification_sent",
        "account_inactive",
        "account_login",
        "account_logout",
        "account_reset_password_done",
        "account_reset_password_from_key",
        "account_reset_password_from_key_done",
        "account_signup",
        "google_callback",
        "google_login",
        "mfa_authenticate",
        "mfa_login_webauthn",
        "social_existing_account",
        "socialaccount_login_cancelled",
        "socialaccount_login_error",
        "socialaccount_signup",
    }
)

#: Views outside ``/meso/`` and ``/accounts/`` a demo may post to.
OPEN_POSTS = frozenset(
    {
        "admin_honeypot:login",  # it exists to record whoever tries it
        "exercises:search",  # a search; it changes nothing
    }
)

#: Refused outside ``/meso/`` whatever the method.
REFUSED_PAGES = frozenset(
    {
        # Mails a copy to the address typed in. Refused on opening, so nobody
        # writes a message that is then thrown away.
        "pages:contact",
        # A GET that creates a customer and an order at Stripe; the purchase
        # would be deleted with the demo.
        "payments:stripe_create_checkout_session",
    }
)

#: Refused inside ``/meso/`` whatever the method. The connector's authorize page
#: is refused by ``connector.oauth.access.user_is_allowed``.
REFUSED_MESO_VIEWS = frozenset(
    {
        "meso:push_subscribe",  # a demo is never sent a notification
        "meso:start_coaching",  # can start a trial; a demo is already a coach
        "meso_connector:connected_app_revoke",
        "meso_connector:connected_apps",
    }
)

NEEDS_ACCOUNT = "That isn't part of the demo. Create a free account to use it."
CONTACT_REFUSED = (
    "The contact form isn't part of the demo. To use it, log out of the demo "
    "first, or email me directly: lance [at] lancegoyke [dot] com"
)

#: Session key, set on entry and removed once the demo has been used.
UNOPENED_KEY = "meso_demo_unopened"


def refuse(request, message=NEEDS_ACCOUNT):
    """Send a demo visitor back to the demo, saying why."""
    messages.info(request, message)
    return redirect("meso:roster")


def _is_refused(request, view_name):
    """Whether a demo session may not make this request. Doesn't check it is one."""
    if request.path.startswith("/meso/"):
        if view_name.startswith("meso_connector:") and not connector_enabled():
            return False  # answers 404 to everyone while it is off
        return view_name in REFUSED_MESO_VIEWS
    if request.path.startswith("/accounts/"):
        return view_name not in OPEN_ACCOUNT_VIEWS
    if view_name in REFUSED_PAGES:
        return True
    return request.method not in SAFE_METHODS and view_name not in OPEN_POSTS


class DemoAccountMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        return self.get_response(request)

    def process_view(self, request, view_func, view_args, view_kwargs):
        view_name = request.resolver_match.view_name
        if request.path.startswith("/meso/"):
            self._note_use(request, view_name)
        if not _is_refused(request, view_name) or not sandbox.is_sandbox(request.user):
            return None
        if view_name in (
            "meso:push_subscribe",
            "payments:stripe_create_checkout_session",
        ):  # called by script
            return JsonResponse({"error": NEEDS_ACCOUNT}, status=403)
        if view_name == "pages:contact":
            return refuse(request, CONTACT_REFUSED)
        return refuse(request)

    @staticmethod
    def _note_use(request, view_name):
        """Any request after the first page load means somebody is there.

        A browser makes one by itself: that first page posts to
        ``meso:demo_opened``. A client that only follows the entry redirect
        never does.
        """
        # Don't open a session (and mark the response as varying by cookie) for
        # a request that has none.
        if settings.SESSION_COOKIE_NAME not in request.COOKIES:
            return
        state = request.session.get(UNOPENED_KEY)
        if state is None:
            return
        if state == "new" and view_name == "meso:roster":
            request.session[UNOPENED_KEY] = "landed"
            return
        del request.session[UNOPENED_KEY]
        if request.user.is_authenticated:
            sandbox.mark_opened(request.user)
