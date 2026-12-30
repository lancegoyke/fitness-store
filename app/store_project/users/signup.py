"""Checks on the email-and-password sign-up form.

allauth's own sign-up takes any address and password, so this form adds the
checks a public sign-up page needs:

* **Turnstile.** The same Cloudflare check the contact form uses
  (:mod:`store_project.pages.turnstile`), under its own action name so a token
  solved for one form cannot be spent on the other. It fails closed the way the
  contact form does: if Cloudflare cannot be reached, or the keys are missing,
  no account is created and the visitor is told so.
* **Disposable addresses.** Addresses at throwaway-mail domains are refused.
  The list comes from the maintained ``disposable-email-domains`` package;
  ``SIGNUP_BLOCKED_EMAIL_DOMAINS`` adds domains to it and
  ``SIGNUP_ALLOWED_EMAIL_DOMAINS`` takes domains out of it. Whole country or
  generic top-level domains are never blocked.
* **One mailbox, one account.** An address that reaches the same mailbox as an
  existing account (see :func:`canonical_email`) is answered the way allauth
  answers an exact duplicate. The typed address is stored as typed, and no
  existing account is changed.

All of this is on the email-and-password form only. Google sign-up, accounts
staff create, invites, and the sandbox do not go through it.
"""

from allauth.account.adapter import get_adapter
from allauth.account.forms import SignupForm
from allauth.account.models import EmailAddress
from allauth.core import context
from disposable_email_domains import allowlist as _package_allowlist
from disposable_email_domains import blocklist as _package_blocklist
from django import forms
from django.conf import settings
from django.contrib.auth import get_user_model
from django.utils.translation import gettext_lazy as _

from store_project.pages import turnstile
from store_project.ratelimit import client_ip

#: Google treats these as one domain, and ignores dots in the local part.
GMAIL_DOMAINS = frozenset({"gmail.com", "googlemail.com"})

DISPOSABLE_EMAIL_MESSAGE = _(
    "We can't create accounts for temporary email addresses. Please use an "
    "address you'll keep, so you can get your receipts and reset your "
    "password if you need to."
)


def _split(email: str) -> tuple[str, str]:
    local, _, domain = email.strip().lower().rpartition("@")
    return local, domain


def canonical_email(email: str) -> str:
    """The mailbox an address delivers to, as far as the provider tells us.

    * A ``+tag`` is dropped for every domain. Plus addressing is the standard
      way to tag mail for one mailbox (Gmail, Outlook, iCloud, Fastmail,
      Proton and most hosted mail support it), so ``ann+shop@example.com`` and
      ``ann@example.com`` are taken to be one person.
    * For Gmail only, dots in the local part are dropped and ``googlemail.com``
      is read as ``gmail.com``. Other providers treat dots as significant.

    Only used to compare addresses. Nothing stores the result.
    """
    local, domain = _split(email)
    if not local:
        return email.strip().lower()
    base = local.split("+", 1)[0]
    if base:
        local = base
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
        domain_pattern = _literal(domain)
    return rf"^{local_pattern}(\+[^@]*)?@{domain_pattern}$"


def mailbox_in_use(email: str) -> bool:
    """Whether an existing account already has an address of this mailbox.

    Looks at the account's own address and at every address allauth holds
    for it, verified or not, which is what allauth's exact-duplicate check
    looks at too.
    """
    pattern = _mailbox_pattern(email)
    User = get_user_model()
    return (
        User.objects.filter(email__iregex=pattern).exists()
        or EmailAddress.objects.filter(email__iregex=pattern).exists()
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
    """Whether the address is at a throwaway-mail domain, or a subdomain of one."""
    _local, domain = _split(email)
    candidates = _domain_and_parents(domain)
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

    def clean_email(self) -> str:
        email = super().clean_email()
        if not email:
            return email
        if is_disposable(email):
            raise forms.ValidationError(DISPOSABLE_EMAIL_MESSAGE)
        if mailbox_in_use(email):
            # Exactly what allauth says for an exact duplicate here, so an
            # address of a known mailbox reveals no more than the address itself.
            raise get_adapter().validation_error("email_taken")
        return email

    def clean(self) -> dict:
        cleaned_data = super().clean()
        request = context.request
        result = turnstile.verify(
            self.data.get(turnstile.TOKEN_FIELD, ""),
            remote_ip=client_ip(request),
            action=settings.TURNSTILE_SIGNUP_ACTION,
        )
        if not result.success:
            raise forms.ValidationError(turnstile_error_message(result))
        return cleaned_data
