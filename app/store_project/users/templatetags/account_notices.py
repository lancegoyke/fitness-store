from django import template
from django.conf import settings

register = template.Library()


@register.inclusion_tag("account/snippets/new_password_notice.html")
def new_password_notice():
    """Tell visitors how to set a new password (``NEW_PASSWORD_NOTICE``).

    Takes no request or form on purpose: the text is the same for everyone, so
    it can't show whether an address has an account.
    """
    return {"show": settings.NEW_PASSWORD_NOTICE}
