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
"""

import logging

from allauth.account.internal.userkit import filter_users_by_email
from allauth.account.models import EmailAddress
from allauth.core.exceptions import ImmediateHttpResponse
from allauth.mfa.models import Authenticator
from allauth.socialaccount.models import SocialAccount
from allauth.socialaccount.providers.base import AuthProcess
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.http import HttpResponseRedirect
from django.urls import reverse
from oauth2_provider.models import get_access_token_model
from oauth2_provider.models import get_grant_model
from oauth2_provider.models import get_refresh_token_model

from store_project.meso.models import PushSubscription
from store_project.users.signup import GMAIL_DOMAINS
from store_project.users.signup import InvalidAddress
from store_project.users.signup import mailbox_users

logger = logging.getLogger(__name__)

#: What the page needs: the address Google gave, and whether to say the account
#: is inactive.
SESSION_KEY = "social_existing_account"


def handle_existing_account(request, sociallogin) -> None:
    """Link the login to the account that has its address, or show the page.

    Does nothing when the login is already linked, when the visitor is
    connecting Google from their settings, or when no account has the address.

    Raises:
        ImmediateHttpResponse: a redirect to the page.
    """
    if sociallogin.is_existing:
        return
    if sociallogin.state.get("process") in (AuthProcess.CONNECT, AuthProcess.REDIRECT):
        return
    if not sociallogin.email_addresses:
        return
    address = sociallogin.email_addresses[0]
    users = _users_with(address.email)
    if not users:
        return
    if (
        settings.GOOGLE_AUTO_LINK_EXISTING_ACCOUNTS
        and len(users) == 1
        and google_is_authority(sociallogin)
        and _link(request, sociallogin, users[0].pk, address.email)
    ):
        return
    request.session[SESSION_KEY] = {
        "email": address.email,
        # Only for someone who has shown the address is theirs.
        "inactive": address.verified and not any(user.is_active for user in users),
    }
    raise ImmediateHttpResponse(
        HttpResponseRedirect(reverse("social_existing_account"))
    )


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
            model.objects.filter(user=user).exists()
            for model in (
                Authenticator,
                SocialAccount,
                get_grant_model(),
                get_access_token_model(),
                get_refresh_token_model(),
            )
        )
    )


@transaction.atomic
def _link(request, sociallogin, user_pk, email: str) -> bool:
    """Link the login to the account if that is safe. Returns whether it did."""
    # Holds off a password change until commit, so the checks stay true.
    user = get_user_model().objects.select_for_update(no_key=True).get(pk=user_pk)
    if not _only_the_mailbox_opens(user, email):
        return False
    # A new unusable password: ends every session of the account and voids any
    # reset link already mailed.
    user.set_unusable_password()
    # Devices signed in before now stop getting the account's notifications too.
    PushSubscription.objects.filter(athlete=user).delete()
    # Every row there is holds this address (checked above). Leave one, verified.
    EmailAddress.objects.filter(user=user).delete()
    EmailAddress.objects.create(
        user=user, email=email.lower(), verified=True, primary=True
    )
    sociallogin.connect(request, user)  # Saves the user.
    logger.info("Linked a Google login to existing account %s", user.pk)
    return True
