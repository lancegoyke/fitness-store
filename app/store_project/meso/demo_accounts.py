"""What a public-demo account may not do, and when one counts as opened.

The public demo (``sandbox.py``) signs an anonymous visitor in as a throwaway
coach. The rest of the site only asks "is this request signed in?", so without
the checks here a demo visitor could do things meant for people who created an
account. They must create one first, on the ordinary sign-up page:

* **Sign-in settings** (everything under ``/accounts/``: email addresses,
  password, passkeys, connected logins). Those pages send mail to the address
  typed into them, and an address plus a password would turn the demo account
  into an ordinary one that never met the sign-up checks.
* **Buying.** The account, and so the purchase, would be deleted within days.
* **Posting challenge scores**, which are public.

:class:`DemoAccountMiddleware` enforces all three. It refuses every
``/accounts/`` page that is not in :data:`OPEN_ACCOUNT_VIEWS`, so a page a later
allauth release adds is refused too. The exception is connecting a Google login:
its callback also serves ordinary Google sign-in, so
``users.adapters.SocialAccountAdapter`` refuses that one.

The middleware also notes when a demo is first used after the page it opens on,
which is what gives it its full lifetime (``sandbox.mark_opened``).
"""

from django.conf import settings
from django.contrib import messages
from django.http import HttpResponseForbidden
from django.http import JsonResponse
from django.shortcuts import redirect

from . import sandbox

#: Account pages an anonymous visitor can use as well: signing in or up, leaving,
#: resetting the password of a real account and confirming its address.
OPEN_ACCOUNT_VIEWS = frozenset(
    {
        "account_confirm_email",
        "account_email_verification_sent",
        "account_inactive",
        "account_login",
        "account_logout",
        "account_reset_password",
        "account_reset_password_done",
        "account_reset_password_from_key",
        "account_reset_password_from_key_done",
        "account_signup",
        "google_callback",
        "google_login",
        "google_login_by_token",
        "mfa_authenticate",
        "mfa_login_webauthn",
        "social_existing_account",
        "socialaccount_login_cancelled",
        "socialaccount_login_error",
        "socialaccount_signup",
    }
)

NEEDS_ACCOUNT = "That isn't part of the demo. Create a free account to use it."

#: Session key, set on entry and removed once the demo has been used.
UNOPENED_KEY = "meso_demo_unopened"


def refuse(request):
    """Send a demo visitor back to the demo, saying why."""
    messages.info(request, NEEDS_ACCOUNT)
    return redirect("meso:roster")


class DemoAccountMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        return self.get_response(request)

    def process_view(self, request, view_func, view_args, view_kwargs):
        match = request.resolver_match
        if request.path.startswith("/meso/"):
            self._note_use(request, match.view_name)
            return None
        if request.path.startswith("/accounts/"):
            if match.view_name not in OPEN_ACCOUNT_VIEWS and sandbox.is_sandbox(
                request.user
            ):
                return refuse(request)
        elif match.view_name == "payments:stripe_create_checkout_session":
            if sandbox.is_sandbox(request.user):
                return JsonResponse({"error": NEEDS_ACCOUNT}, status=403)
        elif match.app_name == "challenges" and request.method == "POST":
            if sandbox.is_sandbox(request.user):
                return HttpResponseForbidden(NEEDS_ACCOUNT)
        return None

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
