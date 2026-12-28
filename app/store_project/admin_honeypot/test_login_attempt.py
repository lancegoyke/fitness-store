"""What a login attempt records, and what the admin shows of it."""

import pytest
from django.urls import reverse

from store_project.admin_honeypot.models import LoginAttempt
from store_project.users.factories import SuperAdminFactory
from store_project.users.factories import UserFactory

pytestmark = pytest.mark.django_db


def test_an_attempt_does_not_record_the_session(client):
    client.force_login(UserFactory())
    key = client.session.session_key
    assert key

    client.post(reverse("admin_honeypot:login"), {"username": "a", "password": "b"})

    values = LoginAttempt.objects.values().get()
    assert values["username"] == "a"
    assert key not in map(str, values.values())


def test_the_admin_still_lists_attempts(client):
    attempt = LoginAttempt.objects.create(username="someone", path="/admin/login/")
    client.force_login(SuperAdminFactory())
    for name, args in (("changelist", ()), ("change", (attempt.pk,))):
        url = reverse(f"admin:admin_honeypot_loginattempt_{name}", args=args)
        response = client.get(url)
        assert response.status_code == 200
        assert "someone" in response.content.decode()
        assert "session_key" not in response.content.decode()
