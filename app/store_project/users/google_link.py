"""Signing in with Google when the address already belongs to an account.

allauth only recognises a Google login that is linked to an account. For any
other it tries to create an account, and when the address is taken it shows a
sign-up form that can never be submitted. Called from
``SocialAccountAdapter.pre_social_login``, this module answers that case:

* **By default** the visitor is sent to a page that says the account exists and
  offers a password-reset mail (``social_existing_account``). Nothing is linked.
  "Belongs to an account" is the rule the email sign-up form uses, so another
  spelling of the same mailbox counts too.
* **With** ``GOOGLE_AUTO_LINK_EXISTING_ACCOUNTS`` **on**, the Google login is
  linked to the account and the visitor is signed in, if Google is the authority
  for the address and nobody else could hold a way into the account.

The danger in linking is an account somebody else opened with the visitor's
address: linking would let the visitor into an account the other person can
still enter. So an account with anything that signs somebody in, or that routes
a reset mail elsewhere, is never linked: a password, a passkey, another social
login, a second address, or a connected app. Its owner gets the page instead.
Staff and superuser accounts are never linked either.

A request that was already running when the account was linked could still add
one of those things afterwards. :func:`install` connects a check for that.
"""

import logging

from allauth.account.adapter import get_adapter as get_account_adapter
from allauth.account.internal.emailkit import valid_email_or_none
from allauth.account.internal.userkit import filter_users_by_email
from allauth.account.models import EmailAddress
from allauth.core.exceptions import ImmediateHttpResponse
from allauth.mfa.models import Authenticator
from allauth.socialaccount.models import SocialAccount
from allauth.socialaccount.providers.base import AuthProcess
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models.signals import post_save
from django.http import HttpResponseRedirect
from django.urls import reverse
from django.utils.translation import gettext_lazy as _
from oauth2_provider.models import get_access_token_model
from oauth2_provider.models import get_grant_model
from oauth2_provider.models import get_refresh_token_model

from store_project.meso.models import PushSubscription
from store_project.users.signup import GMAIL_DOMAINS
from store_project.users.signup import InvalidAddress
from store_project.users.signup import mailbox_users

logger = logging.getLogger(__name__)

#: What the page needs: the address Google gave, and whether to say the account
#: is inactive. Removed once shown, and on sign-in.
SESSION_KEY = "social_existing_account"

NO_ADDRESS_MESSAGE = _(
    "Google didn't give us an email address, so we couldn't sign you in. Please "
    "try again and allow access to your email, or sign up with your email address."
)
CONNECT_MESSAGE = _(
    "You're already signed in. To sign in with Google next time, connect it here."
)


def handle_existing_account(request, sociallogin) -> None:
    """Link the login to the account that has its address, or show the page.

    Does nothing when the login is already linked, when the visitor is
    connecting Google from their settings, or when no account has the address.

    Someone already signed in to the account goes to their connections page. A
    login without a usable address goes back to the sign-in page: allauth would
    offer a form that opens an account for any address typed into it, without the
    checks on the email sign-up form.

    Raises:
        ImmediateHttpResponse: a redirect to one of those pages.
    """
    if sociallogin.is_existing:
        return
    if sociallogin.state.get("process") in (AuthProcess.CONNECT, AuthProcess.REDIRECT):
        return
    address = next(iter(sociallogin.email_addresses), None)
    if address is None or not valid_email_or_none(address.email):
        messages.error(request, NO_ADDRESS_MESSAGE)
        raise _redirect("account_login")
    users = _users_with(address.email)
    if not users:
        return
    if request.user.is_authenticated:
        if request.user.pk in [user.pk for user in users]:
            messages.info(request, CONNECT_MESSAGE)
            raise _redirect("socialaccount_connections")
        # As allauth does when a login is for somebody else.
        get_account_adapter(request).logout(request)
    if (
        settings.GOOGLE_AUTO_LINK_EXISTING_ACCOUNTS
        and len(users) == 1
        and google_is_authority(sociallogin)
        and _link(request, sociallogin, users[0].pk, address.email)
    ):
        _tell_the_owner(request, sociallogin.user)
        return
    request.session[SESSION_KEY] = {
        "email": address.email,
        # Only for someone who has shown the address is theirs.
        "inactive": address.verified and not any(user.is_active for user in users),
    }
    raise _redirect("social_existing_account")


def _redirect(name: str) -> ImmediateHttpResponse:
    return ImmediateHttpResponse(HttpResponseRedirect(reverse(name)))


def _users_with(email: str) -> list:
    """Every account, active or not, that has this address or this mailbox."""
    users = {user.pk: user for user in filter_users_by_email(email)}
    try:
        users |= {user.pk: user for user in mailbox_users(email)}
    except InvalidAddress:
        pass
    return list(users.values())


def google_is_authority(sociallogin) -> bool:
    """Whether Google itself hosts the address, so its word is current.

    ``email_verified`` alone is not enough: for an address at another provider it
    means the person had the mailbox when they opened the Google account, and
    mailboxes change hands. Google's rule is a Gmail address, or a verified one
    on a Workspace account (the ``hd`` claim). See "Verify the Google ID token"
    in Google's sign-in documentation.
    """
    if sociallogin.account.provider != "google":
        return False
    address = sociallogin.email_addresses[0]
    if not address.verified:
        return False
    domain = address.email.rpartition("@")[2].lower()
    return domain in GMAIL_DOMAINS or bool(sociallogin.account.extra_data.get("hd"))


def _access_models() -> tuple:
    """Models whose rows sign somebody in. Any row stops a link."""
    return (
        Authenticator,
        SocialAccount,
        get_grant_model(),
        get_access_token_model(),
        get_refresh_token_model(),
    )


def _only_the_mailbox_opens(user, email: str) -> bool:
    """Whether a reset mail to ``email`` is the only way into this account."""
    return (
        user.is_active
        and not user.is_staff
        and not user.is_superuser
        and user.email.lower() == email.lower()
        and not user.has_usable_password()
        and not EmailAddress.objects.filter(user=user)
        .exclude(email__iexact=email)
        .exists()
        and not any(
            model.objects.filter(user=user).exists() for model in _access_models()
        )
    )


@transaction.atomic
def _link(request, sociallogin, user_pk, email: str) -> bool:
    """Link the login to the account if that is safe. Returns whether it did."""
    # The checks come after the lock, so they see everything committed before it
    # was granted. The lock does not hold off a row being added in another
    # transaction: Django's foreign keys are deferred on PostgreSQL, so an insert
    # locks the account only at its own commit. What makes the two wait for each
    # other is that ``_refuse_if_linked_meanwhile`` locks the account as well.
    user = get_user_model().objects.select_for_update().get(pk=user_pk)
    if not _only_the_mailbox_opens(user, email):
        return False
    # A new unusable password: ends every session of the account and voids any
    # reset link already mailed.
    user.set_unusable_password()
    user.save(update_fields=["password"])
    # Devices signed in before now stop getting the account's notifications too.
    PushSubscription.objects.filter(athlete=user).delete()
    # Every row there is holds this address (checked above). Leave one, verified.
    EmailAddress.objects.filter(user=user).delete()
    EmailAddress.objects.create(
        user=user, email=email.lower(), verified=True, primary=True
    )
    sociallogin.connect(request, user)
    logger.info("Linked a Google login to existing account %s", user.pk)
    return True


def _tell_the_owner(request, user) -> None:
    """Mail the account's address that Google was connected to it."""
    try:
        get_account_adapter(request).send_mail(
            "socialaccount/email/google_linked", user.email, {"user": user}
        )
    except Exception:
        # The link is made and stays; a mail failure must not block signing in.
        logger.exception("Could not send the Google-linked notice for %s", user.pk)


def _refuse_if_linked_meanwhile(sender, instance, created, raw=False, **kwargs):
    """Undo a new way into an account that was linked while it was being added.

    A request that began before the link holds the account as it was then, with
    its old password value, and may save a passkey (say) after the link's checks.
    Reading the current value under a lock is what makes this and a link wait for
    each other; the insert alone would not. If the link was first, the value has
    changed: the row goes and the request is refused. If this gets the lock first,
    the link waits, sees the row, and refuses instead.

    This relies on the row being created with the user object the request loaded:
    one created by ``user_id`` alone would load the current value and always pass.

    Outside a transaction the row exists for the instant before it is removed. If
    it is a passkey, the owner's sign-in may ask for it once; trying again works.
    """
    if raw or not created or not settings.GOOGLE_AUTO_LINK_EXISTING_ACCOUNTS:
        return
    if instance.user_id is None:
        return
    # Before the lock: if it is not loaded yet, this reads it.
    before = instance.user.password
    with transaction.atomic():
        now = (
            get_user_model()
            .objects.select_for_update(no_key=True)
            .values_list("password", flat=True)
            .get(pk=instance.user_id)
        )
        if now == before:
            return
        instance.delete()
    raise PermissionDenied("The account's sign-in changed during this request.")


def install():
    """Connect the check above to every model that can open an account."""
    for model in (EmailAddress, *_access_models()):
        post_save.connect(
            _refuse_if_linked_meanwhile,
            sender=model,
            dispatch_uid=f"google_link.{model._meta.label}",
        )
