"""The project's views for the two django-markdownx editor URLs.

The editor is used on admin forms for models with a ``MarkdownxField``, so both
views use the admin's staff rule and those models' permissions.
"""

from pathlib import Path

from django.core.exceptions import ValidationError
from django.http import HttpResponse
from django.http import JsonResponse
from markdownx.forms import ImageForm
from markdownx.views import ImageUploadView
from markdownx.views import MarkdownifyView
from PIL import Image

from store_project.users.staff_passkey import staff_surface_allowed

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


def may_use_editor(request) -> bool:
    return staff_surface_allowed(request) and any(
        request.user.has_perm(permission) for permission in EDITOR_PERMISSIONS
    )


class RasterImageForm(ImageForm):
    """An editor upload: a JPEG, PNG or GIF image."""

    def clean(self):
        upload = super().clean()
        try:
            with Image.open(upload) as image:
                image_format = image.format
                image.verify()
        except Exception as error:
            raise ValidationError("Upload a JPEG, PNG or GIF image.") from error
        if image_format not in IMAGE_FORMATS:
            raise ValidationError("Upload a JPEG, PNG or GIF image.")
        upload.content_type, extension = IMAGE_FORMATS[image_format]
        upload.name = f"{Path(upload.name).stem}{extension}"
        upload.seek(0)
        return upload


class EditorUploadView(ImageUploadView):
    form_class = RasterImageForm

    def dispatch(self, request, *args, **kwargs):
        if not may_use_editor(request):
            # The editor parses every upload response as JSON.
            return JsonResponse({"error": "Forbidden"}, status=403)
        return super().dispatch(request, *args, **kwargs)


class EditorPreviewView(MarkdownifyView):
    def dispatch(self, request, *args, **kwargs):
        if not may_use_editor(request):
            return HttpResponse("Forbidden", status=403, content_type="text/plain")
        return super().dispatch(request, *args, **kwargs)
