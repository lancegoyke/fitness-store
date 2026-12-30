"""Checks on the email-and-password sign-up form, and the matching reset lookup.

allauth's own sign-up takes any address and password, so this form adds the
checks a public sign-up page needs:

* **Turnstile.** The same Cloudflare check the contact form uses
  (:mod:`store_project.pages.turnstile`), under its own action name so a token
  solved for one form cannot be spent on the other. It fails closed the way the
  contact form does: if Cloudflare cannot be reached, or the keys are missing,
  no account is created and the visitor is told so. The two checks below run
  only once it has passed, so neither answers anyone who has not solved it.
  (allauth's own field checks, such as its exact-duplicate answer and password
  validation, still run first, as they always have.)
* **Disposable addresses.** Addresses at throwaway-mail domains are refused.
  The list comes from the maintained ``disposable-email-domains`` package;
  ``SIGNUP_BLOCKED_EMAIL_DOMAINS`` adds domains to it and
  ``SIGNUP_ALLOWED_EMAIL_DOMAINS`` takes domains out of it. Whole country or
  generic top-level domains are never blocked.
* **One mailbox, one account.** An address that reaches the same mailbox as an
  existing account (see :func:`canonical_email`) is answered the way allauth
  answers an exact duplicate. The typed address is stored as typed, and no
  existing account is changed.

Because the mailbox rule can refuse an address that no account holds exactly,
the password-reset form (:class:`AccountResetPasswordForm`) falls back to the
same mailbox lookup, and mails the accounts it finds at the addresses they have
on file. Whoever was refused at sign-up can always get in that way. Every
spelling of one mailbox shares one reset budget, so the fallback cannot be used
to flood an inbox.

All of this is on the email-and-password forms only. Accounts staff create,
invites, and the sandbox do not go through them. Neither does Google sign-up,
but it applies the same mailbox rule (:mod:`store_project.users.google_link`).
"""

from typing import NamedTuple

import idna
from allauth.account import app_settings as account_settings
from allauth.account.adapter import get_adapter
from allauth.account.forms import ResetPasswordForm
from allauth.account.forms import SignupForm
from allauth.account.forms import default_token_generator
from allauth.account.internal.flows.password_reset import request_password_reset
from allauth.account.models import EmailAddress
from allauth.core import context
from allauth.core.exceptions import ImmediateHttpResponse
from allauth.core.internal import ratelimit
from disposable_email_domains import allowlist as _package_allowlist
from disposable_email_domains import blocklist as _package_blocklist
from django import forms
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.validators import EmailValidator
from django.utils.translation import gettext_lazy as _

from store_project.meso.sandbox import is_reserved_address
from store_project.pages import turnstile
from store_project.ratelimit import client_ip

#: Google treats these as one domain, and ignores dots in the local part.
GMAIL_DOMAINS = frozenset({"gmail.com", "googlemail.com"})

DISPOSABLE_EMAIL_MESSAGE = _(
    "We can't create accounts for temporary email addresses. Please use an "
    "address you'll keep, so you can get your receipts and reset your "
    "password if you need to."
)


#: The most accounts one reset request mails through the mailbox fallback.
MAILBOX_RESET_MAX_ACCOUNTS = 3

#: The rate-limit action that counts reset requests per mailbox.
MAILBOX_RESET_ACTION = "reset_password_mailbox"


class InvalidAddress(ValueError):
    """The address's domain cannot be written as an ASCII host name."""


def _split(email: str) -> tuple[str, str]:
    local, _, domain = email.strip().lower().rpartition("@")
    return local, domain


def _ascii_domain(domain: str) -> str:
    """The domain as DNS spells it: ``bücher.de`` -> ``xn--bcher-kva.de``."""
    try:
        return idna.encode(domain, uts46=True).decode("ascii").lower()
    except (idna.IDNAError, UnicodeError) as error:
        raise InvalidAddress(domain) from error


def _subaddress_domains() -> frozenset[str]:
    return GMAIL_DOMAINS | {d.lower() for d in settings.SUBADDRESS_EMAIL_DOMAINS}


def canonical_email(email: str) -> str:
    """The mailbox an address delivers to, as far as the provider tells us.

    * A ``+tag`` is dropped only at providers that deliver ``name+tag@`` to
      ``name@`` (``SUBADDRESS_EMAIL_DOMAINS``, plus Gmail). Anywhere else
      ``name+tag`` may be a different mailbox, so it is kept.
    * For Gmail only, dots in the local part are dropped and ``googlemail.com``
      is read as ``gmail.com``. Other providers treat dots as significant.
    * The domain is written in its ASCII (IDNA) form.

    Only used to compare addresses. Nothing stores the result.

    Raises:
        InvalidAddress: the domain has no ASCII form.
    """
    local, domain = _split(email)
    domain = _ascii_domain(domain)
    if not local:
        return f"@{domain}"
    if domain in _subaddress_domains():
        local = local.split("+", 1)[0] or local
    if domain in GMAIL_DOMAINS:
        local = local.replace(".", "") or local
        domain = "gmail.com"
    return f"{local}@{domain}"


def _literal(text: str) -> str:
    """``text`` as a regex literal that Python and PostgreSQL read the same way.

    Both treat a backslash before an ASCII punctuation character as that
    character, so that is the only escape used.
    """
    return "".join(
        f"\\{char}" if char.isascii() and not char.isalnum() else char for char in text
    )


def _mailbox_pattern(email: str) -> str:
    """A case-insensitive regex for every stored address of ``email``'s mailbox."""
    local, domain = _split(canonical_email(email))
    if domain == "gmail.com":
        dots = r"\.*"
        local_pattern = dots + dots.join(_literal(char) for char in local) + dots
        domain_pattern = r"(gmail|googlemail)\.com"
    else:
        local_pattern = _literal(local)
        # A stored address may spell an international domain either way.
        spellings = {domain}
        try:
            spellings.add(idna.decode(domain))
        except (idna.IDNAError, UnicodeError):
            pass
        domain_pattern = "(" + "|".join(_literal(s) for s in sorted(spellings)) + ")"
    tag = r"(\+[^@]*)?" if domain in _subaddress_domains() else ""
    return rf"^{local_pattern}{tag}@{domain_pattern}$"


def mailbox_users(email: str) -> list:
    """Every account, active or not, that has an address of this mailbox.

    Looks at the account's own address and at every address allauth holds
    for it, verified or not, which is what allauth's exact-duplicate check
    looks at too.

    Raises:
        InvalidAddress: the domain has no ASCII form.
    """
    pattern = _mailbox_pattern(email)
    User = get_user_model()
    users = {user.pk: user for user in User.objects.filter(email__iregex=pattern)}
    for address in EmailAddress.objects.filter(email__iregex=pattern).select_related(
        "user"
    ):
        users.setdefault(address.user_id, address.user)
    return list(users.values())


def mailbox_in_use(email: str) -> bool:
    """Whether an existing account already has an address of this mailbox.

    Raises:
        InvalidAddress: the domain has no ASCII form.
    """
    return bool(mailbox_users(email))


class MailboxAccount(NamedTuple):
    user: object
    #: The address the account has on file for this mailbox.
    address: str
    #: Whether that address is a verified allauth address.
    verified: bool


def mailbox_accounts(email: str) -> list[MailboxAccount]:
    """Active accounts with an address of this mailbox, each with that address.

    One entry per account. The address is the one the account has on file
    (never the one typed), preferring a verified allauth address, then the
    account's own address, then an unverified allauth address. Accounts with
    a verified address come first, then the oldest.

    Raises:
        InvalidAddress: the domain has no ASCII form.
    """
    pattern = _mailbox_pattern(email)
    User = get_user_model()
    addresses = list(
        EmailAddress.objects.filter(email__iregex=pattern, user__is_active=True)
        .select_related("user")
        .order_by("pk")
    )
    found: dict = {}
    for address in addresses:
        if address.verified:
            found.setdefault(
                address.user_id, MailboxAccount(address.user, address.email, True)
            )
    for user in User.objects.filter(email__iregex=pattern, is_active=True).order_by(
        "pk"
    ):
        found.setdefault(user.pk, MailboxAccount(user, user.email, False))
    for address in addresses:
        found.setdefault(
            address.user_id, MailboxAccount(address.user, address.email, False)
        )
    return sorted(
        found.values(),
        key=lambda entry: (not entry.verified, entry.user.date_joined),
    )


def _domain_and_parents(domain: str) -> list[str]:
    """``a.b.example.com`` -> itself, ``b.example.com``, ``example.com``.

    Never a bare top-level domain, so no rule can block all of ``.com``.
    """
    labels = domain.strip(".").split(".")
    return [".".join(labels[i:]) for i in range(len(labels) - 1)]


def _blocked_domains() -> frozenset[str]:
    extra = {d.lower() for d in settings.SIGNUP_BLOCKED_EMAIL_DOMAINS}
    return frozenset(_package_blocklist) | extra


def _allowed_domains() -> frozenset[str]:
    extra = {d.lower() for d in settings.SIGNUP_ALLOWED_EMAIL_DOMAINS}
    return frozenset(_package_allowlist) | extra


def is_disposable(email: str) -> bool:
    """Whether the address is at a throwaway-mail domain, or a subdomain of one.

    Raises:
        InvalidAddress: the domain has no ASCII form.
    """
    _local, domain = _split(email)
    candidates = _domain_and_parents(_ascii_domain(domain))
    if not candidates:
        return False
    if _allowed_domains().intersection(candidates):
        return False
    return bool(_blocked_domains().intersection(candidates))


def turnstile_error_message(result: turnstile.TurnstileResult) -> str:
    """What to tell a visitor whose sign-up did not pass the bot check."""
    if result.is_unavailable:
        return _(
            "Our bot check is temporarily unavailable, so your account wasn't "
            "created. Please try again in a minute, or sign up with Google."
        )
    if result.is_misconfigured:
        return _(
            "Our bot check isn't working right now, so your account wasn't "
            "created. Sorry about that. Please try again later, or sign up "
            "with Google."
        )
    return _(
        "The bot check didn't pass, so your account wasn't created. If you're "
        "not a bot, please try it again."
    )


class AccountSignupForm(SignupForm):
    """allauth's email-and-password sign-up form, with the checks above.

    Wired in through ``ACCOUNT_FORMS["signup"]``, so the Google sign-up form,
    which allauth builds separately, is unaffected.
    """

    def clean(self) -> dict:
        super().clean()
        result = turnstile.verify(
            self.data.get(turnstile.TOKEN_FIELD, ""),
            remote_ip=client_ip(context.request),
            action=settings.TURNSTILE_SIGNUP_ACTION,
        )
        if not result.success:
            raise forms.ValidationError(turnstile_error_message(result))
        email = self.cleaned_data.get("email")
        if email:
            self._check_address(email)
        return self.cleaned_data

    def _check_address(self, email: str) -> None:
        try:
            if is_disposable(email) or is_reserved_address(email):
                self.add_error("email", DISPOSABLE_EMAIL_MESSAGE)
            elif mailbox_in_use(email):
                # Exactly what allauth says for an exact duplicate, so an
                # address of a known mailbox reveals no more than the address.
                self.add_error("email", get_adapter().validation_error("email_taken"))
        except InvalidAddress:
            self.add_error("email", EmailValidator.message)


def _mailbox_reset_rates() -> str:
    """The per-address part of allauth's ``reset_password`` limit (``5/m/key``).

    Applied once more, keyed on the mailbox rather than the typed spelling. The
    per-IP part is left out: allauth has already counted this request against
    it.
    """
    # If reset_password is ever configured without a /key part, this is empty
    # and the mailbox limit is off.
    rates = account_settings.RATE_LIMITS.get("reset_password") or ""
    return ",".join(
        part.strip() for part in rates.split(",") if part.strip().endswith("/key")
    )


class AccountResetPasswordForm(ResetPasswordForm):
    """allauth's password-reset request, falling back to the mailbox lookup.

    When no account holds the typed address exactly, active accounts with an
    address of the same mailbox (see :func:`canonical_email`) are sent their
    own reset mail at the address they have on file, never at the typed one.
    As in allauth's exact lookup, accounts with a verified address are
    preferred: if any has one, only those are mailed. At most
    ``MAILBOX_RESET_MAX_ACCOUNTS`` are mailed per request, oldest first.

    allauth limits reset requests per typed address, and every spelling of a
    mailbox is a different typed address. So each request that reaches the
    fallback is also counted against the same per-address budget keyed on the
    mailbox, and past it gets allauth's own rate-limited response. It is counted
    whether or not the fallback finds an account. An address that an account
    holds exactly never reaches the fallback: it is not counted against the
    mailbox budget and keeps allauth's own per-address limit. Otherwise the
    page that follows is the same whatever is found.

    Wired in through ``ACCOUNT_FORMS["reset_password"]``.
    """

    def clean_email(self) -> str:
        email = super().clean_email()
        self.mailbox = None
        self.mailbox_matches = []
        if not self.users:
            try:
                self.mailbox = canonical_email(email)
                matches = mailbox_accounts(email)
            except InvalidAddress:
                return email
            verified = [match for match in matches if match.verified]
            self.mailbox_matches = (verified or matches)[:MAILBOX_RESET_MAX_ACCOUNTS]
        return email

    def save(self, request, **kwargs) -> str:
        if is_reserved_address(self.cleaned_data["email"]):
            # A demo account's. The page that follows is the same; nothing is sent.
            return self.cleaned_data["email"]
        if self.users or account_settings.PASSWORD_RESET_BY_CODE_ENABLED:
            return super().save(request, **kwargs)
        if self.mailbox:
            limited = ratelimit.consume_or_429(
                request,
                app="allauth.account",
                action=MAILBOX_RESET_ACTION,
                config={MAILBOX_RESET_ACTION: _mailbox_reset_rates()},
                key=self.mailbox,
            )
            if limited:
                raise ImmediateHttpResponse(limited)
        if not self.mailbox_matches:
            return super().save(request, **kwargs)
        token_generator = kwargs.get("token_generator", default_token_generator)
        for match in self.mailbox_matches:
            request_password_reset(
                request, match.address, [match.user], token_generator
            )
        return self.cleaned_data["email"]
