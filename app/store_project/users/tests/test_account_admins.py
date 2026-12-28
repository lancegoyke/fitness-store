"""In the Django admin, only superusers may see or manage accounts and sites."""

import pytest
from allauth.account.models import EmailAddress
from allauth.account.models import EmailConfirmation
from allauth.mfa.models import Authenticator
from allauth.socialaccount.models import SocialAccount
from allauth.socialaccount.models import SocialApp
from allauth.socialaccount.models import SocialToken
from django.contrib import admin
from django.contrib.auth.models import Group
from django.contrib.auth.models import Permission
from django.contrib.sites.models import Site
from django.db.models import CASCADE
from django.urls import reverse
from oauth2_provider.models import get_application_model

from store_project.pages.models import Page
from store_project.users.account_admins import SuperuserOnlyMixin
from store_project.users.account_admins import install
from store_project.users.account_admins import is_account_model
from store_project.users.factories import SuperAdminFactory
from store_project.users.factories import UserFactory
from store_project.users.models import User

pytestmark = pytest.mark.django_db

MODELS = (
    User,
    Group,
    Authenticator,
    EmailAddress,
    SocialAccount,
    SocialApp,
    SocialToken,
    Site,
)
PASSWORD = "a-long-new-passphrase-42"


@pytest.fixture
def staff(client):
    """Staff holding every model permission, and not a superuser."""
    user = UserFactory(is_staff=True)
    user.user_permissions.set(Permission.objects.all())
    client.force_login(user)
    return user


@pytest.fixture
def superuser(client):
    user = SuperAdminFactory()
    client.force_login(user)
    return user


def _url(model, view, *args):
    opts = model._meta
    return reverse(f"admin:{opts.app_label}_{opts.model_name}_{view}", args=args)


def _row(model):
    if model is User:
        return UserFactory()
    if model is Group:
        return Group.objects.create(name="editors")
    if model is Site:
        return Site.objects.create(domain="other.example.com", name="Other")
    if model is SocialApp:
        return SocialApp.objects.create(provider="google", name="g", client_id="c")
    owner = UserFactory()
    if model is Authenticator:
        return Authenticator.objects.create(
            user=owner, type=Authenticator.Type.TOTP, data={}
        )
    if model is EmailAddress:
        return EmailAddress.objects.create(user=owner, email=owner.email)
    account = SocialAccount.objects.create(user=owner, provider="google", uid="1")
    if model is SocialAccount:
        return account
    return SocialToken.objects.create(app=_row(SocialApp), account=account, token="t")


def _views(model, row):
    return [
        _url(model, "changelist"),
        _url(model, "add"),
        _url(model, "change", row.pk),
        _url(model, "delete", row.pk),
        _url(model, "history", row.pk),
    ]


def _delete_selected(client, model, row, **extra):
    return client.post(
        _url(model, "changelist"),
        {"action": "delete_selected", "_selected_action": [row.pk], **extra},
    )


# --- Which admins are covered -------------------------------------------------


def test_the_account_admins_are_the_expected_ones():
    """A new one is covered already; add it to MODELS so its views are tested."""
    assert {m for m in admin.site._registry if is_account_model(m)} == set(MODELS)


def test_every_registered_account_admin_is_superuser_only():
    unguarded = [
        model._meta.label
        for model, model_admin in admin.site._registry.items()
        if is_account_model(model) and not isinstance(model_admin, SuperuserOnlyMixin)
    ]
    assert unguarded == []


def test_no_other_admin_edits_accounts_inline():
    unguarded = [
        f"{model._meta.label}: {inline.__name__}"
        for model, model_admin in admin.site._registry.items()
        for inline in model_admin.inlines
        if is_account_model(inline.model) and not issubclass(inline, SuperuserOnlyMixin)
    ]
    assert unguarded == []


def test_deleting_other_records_never_cascades_to_an_account():
    routes = [
        f"{model._meta.label} -> {rel.related_model._meta.label}"
        for model in admin.site._registry
        if not is_account_model(model)
        for rel in model._meta.related_objects
        if getattr(rel, "on_delete", None) is CASCADE
        and is_account_model(rel.related_model)
    ]
    assert routes == []


def test_install_covers_admins_registered_by_a_package():
    class ExtraAdmin(admin.ModelAdmin):
        list_filter = ("sent",)

    class OwnRules(admin.ModelAdmin):
        def has_add_permission(self, request):
            return False

    site = admin.AdminSite(name="scratch")
    site.register(EmailConfirmation, ExtraAdmin)
    site.register(get_application_model(), OwnRules)
    site.register(Page)
    install(site)
    install(site)  # Safe to repeat.

    confirmation = site.get_model_admin(EmailConfirmation)
    assert isinstance(confirmation, SuperuserOnlyMixin)
    assert confirmation.list_filter == ("sent",)
    assert not isinstance(site.get_model_admin(Page), SuperuserOnlyMixin)

    # A package's own limits still apply to superusers.
    application = site.get_model_admin(get_application_model())
    request = type("Request", (), {"user": SuperAdminFactory()})
    assert application.has_change_permission(request)
    assert not application.has_add_permission(request)


# --- Staff who are not superusers ---------------------------------------------


@pytest.mark.parametrize("model", MODELS)
def test_staff_are_refused_on_every_view(client, staff, model):
    row = _row(model)
    for url in _views(model, row):
        assert client.get(url).status_code == 403, url
        assert client.get(url, {"_popup": "1"}).status_code == 403, url
        assert client.post(url, {"post": "yes"}).status_code == 403, url
    assert model.objects.filter(pk=row.pk).exists()


@pytest.mark.parametrize("model", MODELS)
def test_staff_cannot_bulk_delete(client, staff, model):
    row = _row(model)
    assert _delete_selected(client, model, row).status_code == 403
    assert _delete_selected(client, model, row, post="yes").status_code == 403
    assert model.objects.filter(pk=row.pk).exists()


def test_staff_do_not_see_the_account_admins_listed(client, staff):
    response = client.get(reverse("admin:index"))
    listed = {
        entry["model"]
        for app in response.context["app_list"]
        for entry in app["models"]
    }
    assert Page in listed
    assert not listed & set(MODELS)


def _new_user(**extra):
    return {
        "username": "fresh",
        "email": "fresh@example.com",
        "password1": PASSWORD,
        "password2": PASSWORD,
        "is_active": "on",
        "is_staff": "on",
        "is_superuser": "on",
        **extra,
    }


@pytest.mark.parametrize("route", ["add", "save as new"])
def test_staff_cannot_create_users(client, staff, route):
    if route == "add":
        response = client.post(_url(User, "add"), _new_user())
    else:
        response = client.post(
            _url(User, "change", UserFactory().pk), _new_user(_saveasnew="1")
        )
    assert response.status_code == 403
    assert not User.objects.filter(username="fresh").exists()


def test_staff_cannot_edit_their_own_account_record(client, staff):
    response = client.post(
        _url(User, "change", staff.pk),
        {
            "email": staff.email,
            "is_active": "on",
            "is_staff": "on",
            "is_superuser": "on",
            "date_joined_0": "2026-01-01",
            "date_joined_1": "00:00:00",
        },
    )
    assert response.status_code == 403
    staff.refresh_from_db()
    assert not staff.is_superuser


def test_staff_cannot_set_a_password_for_an_account(client, staff):
    user = UserFactory()
    url = reverse("admin:auth_user_password_change", args=(user.pk,))
    assert client.get(url).status_code == 403
    response = client.post(
        url,
        {"password1": PASSWORD, "password2": PASSWORD, "usable_password": "true"},
    )
    assert response.status_code == 403
    user.refresh_from_db()
    assert not user.check_password(PASSWORD)


def _make_verified(client, row):
    return client.post(
        _url(EmailAddress, "changelist"),
        {"action": "make_verified", "_selected_action": [row.pk]},
    )


def test_staff_cannot_mark_an_email_address_verified(client, staff):
    row = _row(EmailAddress)
    assert _make_verified(client, row).status_code == 403
    row.refresh_from_db()
    assert not row.verified


def test_staff_cannot_look_up_users_through_autocomplete(client, staff):
    response = client.get(
        reverse("admin:autocomplete"),
        {
            "app_label": "account",
            "model_name": "emailaddress",
            "field_name": "user",
            "term": "a",
        },
    )
    assert response.status_code == 403


def test_staff_cannot_change_or_delete_the_current_site(client, staff):
    site = Site.objects.get_current()
    change = {"domain": "changed.example.com", "name": "Changed"}
    assert client.post(_url(Site, "change", site.pk), change).status_code == 403
    assert (
        client.post(_url(Site, "delete", site.pk), {"post": "yes"}).status_code == 403
    )
    assert Site.objects.get(pk=site.pk).domain == site.domain
    client.logout()
    assert client.get(reverse("account_login")).status_code == 200


def test_staff_can_still_use_other_admins_and_change_their_own_password(client, staff):
    assert client.get(_url(Page, "changelist")).status_code == 200
    assert client.get(_url(Page, "add")).status_code == 200
    assert client.get(reverse("admin:password_change")).status_code == 200


# --- Superusers ---------------------------------------------------------------


@pytest.mark.parametrize("model", MODELS)
def test_superusers_keep_every_view(client, superuser, model):
    row = _row(model)
    for url in _views(model, row):
        assert client.get(url).status_code == 200, url
    assert _delete_selected(client, model, row).status_code == 200
    assert _delete_selected(client, model, row, post="yes").status_code == 302
    assert not model.objects.filter(pk=row.pk).exists()


def test_superusers_can_still_manage_users(client, superuser):
    assert client.post(_url(User, "add"), _new_user()).status_code == 302
    user = User.objects.get(username="fresh")
    assert user.is_staff and user.is_superuser

    url = reverse("admin:auth_user_password_change", args=(user.pk,))
    assert client.get(url).status_code == 200
    response = client.post(_url(User, "delete", user.pk), {"post": "yes"})
    assert response.status_code == 302
    assert not User.objects.filter(pk=user.pk).exists()


def test_superusers_can_still_change_the_site(client, superuser):
    site = _row(Site)
    change = {"domain": "changed.example.com", "name": "Changed"}
    assert client.post(_url(Site, "change", site.pk), change).status_code == 302
    site.refresh_from_db()
    assert site.domain == "changed.example.com"


def test_superusers_can_still_mark_an_email_address_verified(client, superuser):
    row = _row(EmailAddress)
    assert _make_verified(client, row).status_code == 302
    row.refresh_from_db()
    assert row.verified
