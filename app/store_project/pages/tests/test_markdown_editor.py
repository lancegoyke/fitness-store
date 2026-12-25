"""Access and upload rules for the admin's markdown editor endpoints."""

import errno
import logging
import struct
import zlib
from io import BytesIO
from unittest import mock

import pytest
from django.contrib.auth.models import Permission
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.urls import reverse
from markdownx.utils import scale_and_crop
from PIL import Image

from store_project.pages import markdown_editor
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
        # The stored name and type follow the file's real format.
        ("PNG", "a.html", "image/png", ".png"),
        ("PNG", "a.png", "image/gif", ".png"),
        ("GIF", "a.svg", "image/gif", ".gif"),
        ("JPEG", "...", "image/png", ".jpg"),
    ],
)
def test_raster_images_are_stored_with_a_matching_name(
    storage, fmt, name, content_type, extension
):
    client = _client(SuperAdminFactory())
    resp = _upload(client, _image(fmt, name, content_type))
    assert resp.status_code == 200, resp.content
    path, saved = storage.save.call_args.args
    assert path.endswith(extension)
    assert (
        saved.content_type
        == {
            ".jpg": "image/jpeg",
            ".png": "image/png",
            ".gif": "image/gif",
        }[extension]
    )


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
        ("a.svg", SVG, "image/gif"),
        ("a.svg", SVG, "image/png"),
        ("a.gif", b"<html></html>", "image/gif"),
        ("a.png", _bmp(), "image/png"),
    ],
    ids=["svg", "bmp", "text", "svg-as-gif", "svg-as-png", "html", "bmp-as-png"],
)
def test_other_files_are_refused(storage, name, body, content_type):
    client = _client(SuperAdminFactory())
    resp = _upload(client, SimpleUploadedFile(name, body, content_type))
    assert resp.status_code == 400
    assert resp.headers["Content-Type"] == "application/json"
    storage.save.assert_not_called()


def _bytes(fmt="PNG", size=(4, 4), mode="RGB", frames=1):
    images = [
        Image.effect_noise(size, 40 + number).convert(mode) for number in range(frames)
    ]
    extra = {"save_all": True, "append_images": images[1:]} if frames > 1 else {}
    data = BytesIO()
    images[0].save(data, fmt, **extra)
    return data.getvalue()


def _post(body, name="a.png", content_type="image/png"):
    client = _client(SuperAdminFactory())
    return _upload(client, SimpleUploadedFile(name, body, content_type))


def _errors(caplog):
    return [record for record in caplog.records if record.levelno >= logging.ERROR]


def _assert_refused(resp, storage):
    assert resp.status_code == 400
    assert resp.headers["Content-Type"] == "application/json"
    assert "image_code" not in resp.json()
    storage.save.assert_not_called()


@pytest.mark.parametrize(
    "fmt,keep",
    [
        ("JPEG", 0.6),
        ("PNG", 0.6),
        ("GIF", 0.6),
    ],
    ids=["jpeg", "png", "gif"],
)
def test_truncated_images_are_refused(storage, caplog, fmt, keep):
    body = _bytes(fmt, (64, 64))
    resp = _post(body[: int(len(body) * keep)], content_type=f"image/{fmt.lower()}")
    _assert_refused(resp, storage)
    assert not _errors(caplog)


@pytest.mark.parametrize("fmt", ["PNG", "JPEG"])
@pytest.mark.parametrize("size", [(5000, 1), (1, 5000)], ids=["wide", "tall"])
def test_images_too_thin_to_resize_are_refused(storage, fmt, size, caplog):
    resp = _post(_bytes(fmt, size), content_type=f"image/{fmt.lower()}")
    _assert_refused(resp, storage)
    assert not _errors(caplog)


@pytest.mark.parametrize("fmt", ["PNG", "JPEG", "GIF"])
def test_images_over_the_pixel_limit_are_refused(storage, monkeypatch, fmt, caplog):
    monkeypatch.setattr(markdown_editor, "MAX_PIXELS", 99)
    resp = _post(_bytes(fmt, (10, 10)), content_type=f"image/{fmt.lower()}")
    _assert_refused(resp, storage)
    assert not _errors(caplog)
    assert resp.json() == {"__all__": ["Upload a smaller image."]}


def test_an_image_far_over_the_limit_is_refused(storage, monkeypatch, caplog):
    # Pillow itself raises at twice this setting.
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 20)
    resp = _post(_bytes(size=(10, 10)))
    _assert_refused(resp, storage)
    assert not _errors(caplog)
    assert resp.json() == {"__all__": ["Upload a smaller image."]}


@pytest.mark.parametrize(
    "fmt,size,mode,frames",
    [
        ("PNG", (900, 600), "RGBA", 1),
        ("PNG", (900, 600), "P", 1),
        ("PNG", (900, 600), "I;16", 1),
        ("JPEG", (900, 600), "CMYK", 1),
        ("JPEG", (900, 600), "L", 1),
        ("GIF", (64, 64), "RGB", 3),
    ],
    ids=["rgba", "palette", "16-bit", "cmyk", "greyscale", "animated"],
)
def test_ordinary_images_are_accepted(storage, fmt, size, mode, frames):
    content_type = f"image/{fmt.lower()}"
    body = _bytes(fmt, size, mode, frames)
    saved = {}
    # The file is closed with the request, so read it while it is being saved.
    storage.save.side_effect = lambda path, content: saved.update(
        type=content.content_type, body=content.read()
    )
    resp = _post(body, content_type=content_type)
    assert resp.status_code == 200
    assert saved["type"] == content_type
    with Image.open(BytesIO(saved["body"])) as image:
        assert image.format == fmt
        assert max(image.size) <= 500
        assert getattr(image, "n_frames", 1) == frames


def test_only_the_first_frame_of_a_gif_is_read(storage):
    body = _bytes("GIF", (64, 64), frames=3)
    resp = _post(body[: int(len(body) * 0.6)], content_type="image/gif")
    assert resp.status_code == 200
    storage.save.assert_called_once()


@pytest.mark.parametrize("fmt", ["PNG", "JPEG"])
def test_each_image_is_resized_once(storage, fmt):
    with mock.patch("markdownx.forms.scale_and_crop", wraps=scale_and_crop) as resize:
        resp = _post(_bytes(fmt, (900, 600)), content_type=f"image/{fmt.lower()}")
    assert resp.status_code == 200
    resize.assert_called_once()


@pytest.mark.parametrize(
    "error",
    [MemoryError(), AttributeError("changed"), OSError(errno.EIO, "read failed")],
    ids=["memory", "library", "read"],
)
@pytest.mark.parametrize(
    "target", ["PIL.ImageFile.ImageFile.verify", "markdownx.forms.scale_and_crop"]
)
def test_unexpected_errors_are_refused_and_logged(storage, caplog, target, error):
    body = _bytes("JPEG")
    with mock.patch(target, side_effect=error):
        resp = _post(body, content_type="image/jpeg")
    _assert_refused(resp, storage)
    [record] = [r for r in _errors(caplog) if r.name == markdown_editor.__name__]
    assert record.exc_info[1] is error


@pytest.mark.parametrize("fmt", ["PNG", "GIF"])
def test_storage_errors_are_not_turned_into_refusals(storage, fmt):
    storage.save.side_effect = OSError("storage is unavailable")
    with pytest.raises(OSError, match="storage is unavailable"):
        _post(_bytes(fmt), content_type=f"image/{fmt.lower()}")


def _palette_png_without_a_palette():
    def chunk(kind, data):
        crc = struct.pack(">I", zlib.crc32(kind + data))
        return struct.pack(">I", len(data)) + kind + data + crc

    return b"".join(
        [
            b"\x89PNG\r\n\x1a\n",
            chunk(b"IHDR", struct.pack(">IIBBBBB", 4, 4, 8, 3, 0, 0, 0)),
            chunk(b"tRNS", b""),
            chunk(b"IDAT", zlib.compress(bytes(5) * 4)),
            chunk(b"IEND", b""),
        ]
    )


def _assert_same_as_a_normal_refusal(resp, storage):
    _assert_refused(resp, storage)
    normal = _post(b"notes")
    assert resp.content == normal.content
    assert resp.headers["Content-Type"] == normal.headers["Content-Type"]


@pytest.mark.parametrize(
    "error", [OSError("encoder error"), ValueError("bad mode")], ids=["os", "value"]
)
def test_an_image_that_cannot_be_encoded_is_refused(storage, caplog, error):
    body = _bytes()
    with mock.patch("PIL.Image.Image.save", side_effect=error):
        resp = _post(body)
    _assert_same_as_a_normal_refusal(resp, storage)
    assert not _errors(caplog)


def test_a_png_without_its_palette_is_refused(storage, caplog):
    resp = _post(_palette_png_without_a_palette())
    _assert_same_as_a_normal_refusal(resp, storage)
    # Pillow fails here with an error of its own, which is worth a report.
    [record] = _errors(caplog)
    assert record.name == markdown_editor.__name__
