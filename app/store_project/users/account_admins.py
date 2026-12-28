"""Account and site admins are for superusers only.

Users, groups, email addresses, social logins, passkeys and other sign-in
records decide who can sign in as whom, and with what access. Model permissions
are too coarse for that, so in the Django admin only superusers may see or
manage them, whatever permissions another staff account holds. The same goes for
the Sites record, which sign-in and the links in emails depend on.

:func:`install` covers every model of the apps in :data:`ACCOUNT_APPS`, so a
model a package registers in a later release is covered too. It narrows who may
use each package's own admin and changes nothing else about it.
"""

from django.contrib import admin

ACCOUNT_APPS = (
    "allauth",
    "django.contrib.auth",
    "django.contrib.sessions",
    "django.contrib.sites",
    "oauth2_provider",
    "store_project.users",
)


class SuperuserOnlyMixin:
    """Refuse everyone but superusers; for them the admin's own rules apply."""

    def has_module_permission(self, request):
        return request.user.is_superuser and super().has_module_permission(request)

    def has_view_permission(self, request, obj=None):
        return request.user.is_superuser and super().has_view_permission(request, obj)

    def has_add_permission(self, request, *args):
        # Inlines are also passed the parent object.
        return request.user.is_superuser and super().has_add_permission(request, *args)

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser and super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        return request.user.is_superuser and super().has_delete_permission(request, obj)


def is_account_model(model):
    """Does ``model``, or a model it extends or proxies, belong to an account app?"""
    for base in model.__mro__:
        app = base._meta.app_config if hasattr(base, "_meta") else None
        if app and any(
            app.name == name or app.name.startswith(f"{name}.") for name in ACCOUNT_APPS
        ):
            return True
    return False


def install(site=None):
    """Restrict the account admins. Call from ``ready()``, after autodiscovery."""
    site = site or admin.site
    for model, model_admin in list(site._registry.items()):
        base = type(model_admin)
        if not is_account_model(model) or issubclass(base, SuperuserOnlyMixin):
            continue
        site.unregister(model)
        site.register(model, type(base.__name__, (SuperuserOnlyMixin, base), {}))
