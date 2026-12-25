"""The project's views for the two django-markdownx editor URLs.

The editor is used on admin forms for models with a ``MarkdownxField``, so both
views use the admin's staff rule and those models' permissions.
"""

import logging

from django.core.exceptions import ValidationError
from django.http import HttpResponse
from django.http import JsonResponse
from markdownx.forms import ImageForm
from markdownx.views import ImageUploadView
from markdownx.views import MarkdownifyView
from PIL import Image

from store_project.users.staff_passkey import staff_surface_allowed

logger = logging.getLogger(__name__)

EDITOR_PERMISSIONS = tuple(
    f"{app}.{action}_{model}"
    for app, model in (("pages", "page"), ("products", "book"), ("products", "program"))
    for action in ("add", "change")
)
# Pillow format -> (content type, extension). MPO is a multi-picture JPEG.
IMAGE_FORMATS = {
    "JPEG": ("image/jpeg", ".jpg"),
    "MPO": ("image/jpeg", ".jpg"),
    "PNG": ("image/png", ".png"),
    "GIF": ("image/gif", ".gif"),
}
# At this size one upload adds about this much to a web worker: 25 MB (greyscale
# or palette PNG), 110 to 125 MB (baseline JPEG, RGB PNG), 170 MB (progressive
# JPEG with reduced colour resolution, about 260 MB with full), 220 MB
# (transparent PNG) or 295 MB (progressive CMYK JPEG). Both workers share a
# 512 MB container, so two large uploads at once can exceed it.
MAX_PIXELS = 25_000_000
NOT_AN_IMAGE = "Upload a JPEG, PNG or GIF image."
TOO_LARGE = "Upload a smaller image."


def may_use_editor(request) -> bool:
    return staff_surface_allowed(request) and any(
        request.user.has_perm(permission) for permission in EDITOR_PERMISSIONS
    )


class ImageProcessingError(Exception):
    """The editor library could not resize or re-encode an image."""


def _log_if_unexpected(error) -> None:
    """Log anything that is not the usual result of reading a bad file.

    Call from an ``except`` block. Pillow reports a damaged file with these
    types; an ``OSError`` with an ``errno`` is a real read error.
    """
    bad_file = isinstance(error, (OSError, SyntaxError, ValueError, EOFError))
    if not bad_file or getattr(error, "errno", None) is not None:
        logger.exception("Could not process an editor image")


def _check_header(upload) -> str:
    """Check the format and size without resizing, and return the Pillow format."""
    upload.seek(0)
    with Image.open(upload) as image:
        image_format = image.format
        if image_format not in IMAGE_FORMATS:
            raise ValidationError(NOT_AN_IMAGE)
        if image.width * image.height > MAX_PIXELS:
            raise ValidationError(TOO_LARGE)
        image.verify()
    # A GIF is stored as sent, so nothing later reads it: decode the first frame
    # here. The other formats are decoded once, when they are resized.
    if image_format == "GIF":
        upload.seek(0)
        with Image.open(upload) as image:
            image.load()
    upload.seek(0)
    return image_format


class RasterImageForm(ImageForm):
    """An editor upload: a JPEG, PNG or GIF image."""

    def clean(self):
        upload = super().clean()
        try:
            image_format = _check_header(upload)
        except ValidationError:
            raise
        except Image.DecompressionBombError as error:
            raise ValidationError(TOO_LARGE) from error
        except Exception as error:
            _log_if_unexpected(error)
            raise ValidationError(NOT_AN_IMAGE) from error
        upload.content_type, extension = IMAGE_FORMATS[image_format]
        upload.name = f"upload{extension}"
        return upload

    def _process_raster(self, image, extension):
        # Only the image work is wrapped: storage errors from save() still raise.
        try:
            return super()._process_raster(image, extension)
        except Exception as error:
            _log_if_unexpected(error)
            raise ImageProcessingError from error


class EditorUploadView(ImageUploadView):
    form_class = RasterImageForm

    def dispatch(self, request, *args, **kwargs):
        if not may_use_editor(request):
            # The editor parses every upload response as JSON.
            return JsonResponse({"error": "Forbidden"}, status=403)
        return super().dispatch(request, *args, **kwargs)

    def form_valid(self, form):
        # The library resizes and stores the image here, after validation.
        try:
            return super().form_valid(form)
        except ImageProcessingError:
            # Not form.add_error(): cleaned_data is the upload, closed by now.
            return JsonResponse({"__all__": [NOT_AN_IMAGE]}, status=400)


class EditorPreviewView(MarkdownifyView):
    def dispatch(self, request, *args, **kwargs):
        if not may_use_editor(request):
            return HttpResponse("Forbidden", status=403, content_type="text/plain")
        return super().dispatch(request, *args, **kwargs)
