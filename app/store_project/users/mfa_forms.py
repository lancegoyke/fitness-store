"""allauth MFA form overrides (wired up via ``MFA_FORMS`` in settings)."""

from allauth.mfa.webauthn.forms import AddWebAuthnForm


class AddPasskeyForm(AddWebAuthnForm):
    """Pre-check "Passwordless" when adding a key.

    Only passwordless keys work with "Sign in with a passkey" on the login
    page (and so for staff access to /backside/ without a password step), so
    that's the default; people can still untick it for a plain second factor.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if "passwordless" in self.fields:
            self.fields["passwordless"].initial = True
