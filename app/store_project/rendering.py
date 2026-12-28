"""Turn stored text that may contain markup into HTML that is safe to output.

Every page that shows such text goes through this module, and it is the only
place that marks text from the database as safe. Views call
:func:`render_markdown` or :func:`render_lines` and templates print the result
with a plain ``{{ content }}``: no ``|safe`` and no ``{% autoescape off %}``
(``pages/tests/test_rendering.py`` checks this).

The allowlist is what Markdown itself produces with the extensions this project
enables (none). If ``MARKDOWNX_MARKDOWN_EXTENSIONS`` is ever set, add the tags
the extension needs here.
"""

import nh3
from django.utils.safestring import SafeString
from django.utils.safestring import mark_safe
from markdownx.utils import markdownify

ALLOWED_TAGS = {
    "a",
    "blockquote",
    "br",
    "code",
    "em",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "hr",
    "img",
    "li",
    "ol",
    "p",
    "pre",
    "strong",
    "ul",
}
ALLOWED_ATTRIBUTES = {
    "a": {"href", "title"},
    "img": {"alt", "src", "title"},
}
# Attributes limited to certain values (nh3 wants them left out of the above).
ALLOWED_ATTRIBUTE_VALUES = {"a": {"target": {"_blank"}}}
# Relative URLs are also kept.
ALLOWED_URL_SCHEMES = {"http", "https", "mailto"}
LINK_REL = "noopener noreferrer"


def clean_html(html: str) -> SafeString:
    """Keep only the allowed tags, attributes and URL schemes of ``html``."""
    return mark_safe(
        nh3.clean(
            html,
            tags=ALLOWED_TAGS,
            attributes=ALLOWED_ATTRIBUTES,
            tag_attribute_values=ALLOWED_ATTRIBUTE_VALUES,
            url_schemes=ALLOWED_URL_SCHEMES,
            link_rel=LINK_REL,
        )
    )


def render_markdown(text: str) -> SafeString:
    """Markdown to HTML. Also renders the admin editor's preview."""
    return clean_html(markdownify(text))


def render_lines(text: str) -> SafeString:
    """Text with simple inline HTML, one paragraph per line."""
    # Cleaned as a whole, so a tag opened on one line can close on a later one.
    return clean_html("\n".join(f"<p>{line}</p>" for line in text.splitlines()))
