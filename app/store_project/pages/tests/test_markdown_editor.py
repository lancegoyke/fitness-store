"""Access and upload rules for the admin's markdown editor endpoints."""

from io import BytesIO
from unittest import mock

import pytest
from django.contrib.auth.models import Permission
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.urls import reverse
from PIL import Image

from store_project.users.factories import SuperAdminFactory
from store_project.users.factories import UserFactory

pytestmark = pytest.mark.django_db

XHR = {"HTTP_X_REQUESTED_WITH": "XMLHttpRequest"}


@pytest.fixture
def storage():
    with mock.patch("markdownx.forms.default_storage") as patched:
        patched.url.side_effect = lambda path: f"/media/{path}"
        yield patched


def _image(fmt="PNG", name="photo.png", content_type="image/png"):
    data = BytesIO()
    Image.new("RGB", (4, 4)).save(data, fmt)
    return SimpleUploadedFile(name, data.getvalue(), content_type)


def _upload(client, upload):
    return client.post(reverse("markdownx_upload"), {"image": upload}, **XHR)


def _preview(client):
    return client.post(reverse("markdownx_markdownify"), {"content": "# Title"}, **XHR)


def _staff(*codenames):
    user = UserFactory(is_staff=True)
    for codename in codenames:
        app_label, name = codename.split(".")
        user.user_permissions.add(
            Permission.objects.get(content_type__app_label=app_label, codename=name)
        )
    return user


def _client(user=None):
    client = Client()
    if user:
        client.force_login(user)
    return client


def test_the_editor_still_points_at_these_urls():
    assert reverse("markdownx_upload") == "/markdownx/upload/"
    assert reverse("markdownx_markdownify") == "/markdownx/markdownify/"


@pytest.mark.parametrize("who", ["anonymous", "user", "staff_without_permission"])
def test_others_are_refused(storage, who):
    client = _client(
        {
            "anonymous": lambda: None,
            "user": UserFactory,
            "staff_without_permission": _staff,
        }[who]()
    )
    upload = _upload(client, _image())
    preview = _preview(client)
    assert upload.status_code == preview.status_code == 403
    # The editor runs JSON.parse on every upload response.
    assert upload.headers["Content-Type"] == "application/json"
    assert "image_code" not in upload.json()
    assert b"<h1>" not in preview.content
    storage.save.assert_not_called()


def test_a_user_with_the_permission_but_not_staff_is_refused(storage):
    user = UserFactory()
    user.user_permissions.add(
        Permission.objects.get(content_type__app_label="pages", codename="change_page")
    )
    assert _upload(_client(user), _image()).status_code == 403
    assert _preview(_client(user)).status_code == 403
    storage.save.assert_not_called()


@pytest.mark.parametrize(
    "permission",
    [
        "pages.add_page",
        "pages.change_page",
        "products.change_book",
        "products.add_program",
    ],
)
def test_staff_who_can_edit_a_markdown_field_get_the_editor(storage, permission):
    client = _client(_staff(permission))
    upload = _upload(client, _image())
    assert upload.status_code == 200
    assert upload.headers["Content-Type"] == "application/json"
    assert upload.json()["image_code"].startswith("![](/media/markdownx/")
    preview = _preview(client)
    assert preview.status_code == 200
    assert preview.headers["Content-Type"].startswith("text/html")
    assert preview.content == b"<h1>Title</h1>"


def test_a_superuser_gets_the_editor(storage):
    client = _client(SuperAdminFactory())
    assert _upload(client, _image()).status_code == 200
    assert _preview(client).status_code == 200


def test_staff_need_a_passkey_session_as_in_the_admin(storage, settings):
    settings.STAFF_REQUIRE_PASSKEY = True
    client = _client(SuperAdminFactory())
    assert _upload(client, _image()).status_code == 403
    assert _preview(client).status_code == 403
    storage.save.assert_not_called()


def test_the_post_still_needs_a_csrf_token(storage):
    client = Client(enforce_csrf_checks=True)
    client.force_login(SuperAdminFactory())
    assert _upload(client, _image()).status_code == 403
    assert _preview(client).status_code == 403
    storage.save.assert_not_called()


@pytest.mark.parametrize(
    "fmt,name,content_type,extension",
    [
        ("PNG", "a.png", "image/png", ".png"),
        ("JPEG", "a.jpeg", "image/jpeg", ".jpg"),
        ("GIF", "a.gif", "image/gif", ".gif"),
    ],
)
def test_raster_images_are_stored_with_a_matching_name(
    storage, fmt, name, content_type, extension
):
    client = _client(SuperAdminFactory())
    resp = _upload(client, _image(fmt, name, content_type))
    assert resp.status_code == 200, resp.content
    assert storage.save.call_args.args[0].endswith(extension)


SVG = b'<svg xmlns="http://www.w3.org/2000/svg"/>'


def _bmp():
    data = BytesIO()
    Image.new("RGB", (4, 4)).save(data, "BMP")
    return data.getvalue()


@pytest.mark.parametrize(
    "name,body,content_type",
    [
        ("a.svg", SVG, "image/svg+xml"),
        ("a.bmp", _bmp(), "image/bmp"),
        ("a.txt", b"notes", "text/plain"),
    ],
    ids=["svg", "bmp", "text"],
)
def test_other_files_are_refused(storage, name, body, content_type):
    client = _client(SuperAdminFactory())
    resp = _upload(client, SimpleUploadedFile(name, body, content_type))
    assert resp.status_code == 400
    assert resp.headers["Content-Type"] == "application/json"
    storage.save.assert_not_called()
