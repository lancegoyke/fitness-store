"""The admin's user list leaves the public demo's accounts out by default."""

import pytest
from django.urls import reverse

from store_project.meso import sandbox
from store_project.users.factories import SuperAdminFactory
from store_project.users.factories import UserFactory
from store_project.users.models import User

pytestmark = pytest.mark.django_db

URL = "/backside/users/user/"


@pytest.fixture
def owner(client):
    user = SuperAdminFactory()
    client.force_login(user)
    return user


@pytest.fixture
def real(owner):
    return UserFactory(name="Real Person")


@pytest.fixture
def demo_coach(owner):
    return sandbox.create_sandbox()


def _listed(client, **params):
    response = client.get(URL, params)
    assert response.status_code == 200
    return response, {user.pk for user in response.context["cl"].result_list}


def test_demo_accounts_are_hidden_by_default(client, owner, real, demo_coach):
    response, listed = _listed(client)
    assert listed == {owner.pk, real.pk}
    assert "Demo account" not in response.content.decode()


def test_searching_leaves_them_out_too(client, real, demo_coach):
    assert _listed(client, q="Demo Coach")[1] == set()
    assert _listed(client, q="Demo Coach", demo="all")[1] == {demo_coach.pk}


def test_they_can_be_shown_and_are_marked(client, owner, real, demo_coach):
    response, listed = _listed(client, demo="all")
    assert len(listed) == 8  # the owner, one person, a coach and five athletes
    assert response.content.decode().count("Demo account</td>") == 6


def test_only_demo_accounts(client, owner, real, demo_coach):
    listed = _listed(client, demo="only")[1]
    assert len(listed) == 6
    assert demo_coach.pk in listed
    assert not {owner.pk, real.pk} & listed


def test_the_filter_offers_hide_first_and_selected(client, demo_coach):
    response, _ = _listed(client)
    spec = response.context["cl"].filter_specs[0]
    choices = list(spec.choices(response.context["cl"]))
    assert [(str(c["display"]), bool(c["selected"])) for c in choices] == [
        ("Hide", True),
        ("Show", False),
        ("Only demo accounts", False),
    ]


def test_an_address_that_looks_like_a_demo_does_not_hide_an_account(client, owner):
    user = UserFactory(email="someone@sandbox.invalid")
    assert user.pk in _listed(client)[1]


def test_staff_are_never_hidden(client, owner, demo_coach):
    User.objects.filter(pk=demo_coach.pk).update(is_staff=True)
    assert demo_coach.pk in _listed(client)[1]


def test_demo_accounts_can_still_be_opened_and_deleted(client, owner, demo_coach):
    change = reverse("admin:users_user_change", args=[demo_coach.pk])
    assert client.get(change).status_code == 200
    # Together: an athlete's training log keeps the coach from going alone.
    listed = _listed(client, demo="only")[1]
    response = client.post(
        f"{URL}?demo=only",
        {
            "action": "delete_selected",
            "_selected_action": list(listed),
            "post": "yes",
        },
    )
    assert response.status_code == 302
    assert set(User.objects.values_list("pk", flat=True)) == {owner.pk}


def _total(client, **params):
    return _listed(client, **params)[0].context["cl"].full_result_count


def test_the_total_leaves_hidden_accounts_out(client, owner, real, demo_coach):
    response, listed = _listed(client)
    assert response.context["cl"].result_count == len(listed) == 2
    assert _total(client) == 2
    assert _total(client, q="Real") == 2
    assert "2 total" in _listed(client, q="Real")[0].content.decode()
    assert _total(client, demo="all") == 8


def test_an_unknown_choice_means_the_default(client, owner, real, demo_coach):
    response, listed = _listed(client, demo="nonsense")
    assert listed == {owner.pk, real.pk}
    changelist = response.context["cl"]
    assert changelist.full_result_count == 2
    choices = list(changelist.filter_specs[0].choices(changelist))
    assert [bool(choice["selected"]) for choice in choices] == [True, False, False]


def test_the_admin_can_set_a_demo_address_and_is_told_what_it_does(client, real):
    change = reverse("admin:users_user_change", args=[real.pk])
    page = client.get(change)
    assert "makes this a demo account" in page.content.decode()
    form = page.context["adminform"].form
    data = {k: v for k, v in form.initial.items() if v not in (None, [])}
    data |= {
        "email": "someone@sandbox.invalid",
        "date_joined_0": "2026-01-01",
        "date_joined_1": "00:00:00",
    }
    assert client.post(change, data).status_code == 302
    real.refresh_from_db()
    assert sandbox.is_sandbox(real)
