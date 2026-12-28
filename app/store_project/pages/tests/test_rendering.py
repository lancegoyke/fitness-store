"""Stored text is output as an allowlisted subset of HTML, everywhere."""

import html
import re
from pathlib import Path

import pytest
from django.contrib.auth.models import Permission
from django.template.loader import render_to_string
from django.urls import reverse
from markdownx.utils import markdownify

import store_project
from store_project.challenges.models import Challenge
from store_project.pages.models import Page
from store_project.products.factories import BookFactory
from store_project.products.factories import ProgramFactory
from store_project.rendering import clean_html
from store_project.rendering import render_lines
from store_project.rendering import render_markdown
from store_project.users.factories import UserFactory

PROJECT = Path(store_project.__file__).parent

HOSTILE = """\
<script>marker()</script>

<img src="x.png" onerror="marker()">

[link](javascript:marker()) <a href="JaVa&#115;cript:marker()">raw link</a>

<a href="data:text/html,marker()">data link</a>

<iframe src="https://example.com/marker"></iframe>

<svg onload="marker()"><script>marker()</script></svg>

<math><mtext><style><img src=x onerror="marker()"></style></mtext></math>

<form action="/marker"><input name="marker" autofocus onfocus="marker()"></form>

<p style="position:fixed" onclick="marker()" id="marker" class="marker">styled</p>
"""
FORBIDDEN = re.compile(
    r"<(script|iframe|svg|math|style|form|input|object|embed)\b"
    r"|<[^>]*\s(on\w+|style|id|class|srcdoc)\s*="
    r"|<[^>]*(javascript|data):",
    re.IGNORECASE,
)
MARKDOWN = """\
# One

###### Six

A *soft* and **strong** line with `code` and a [link](https://example.com/a?b=1&c=2 "Title").
Hard break\x20\x20
here, an autolink <https://example.com/> and 5 < 6 & 7 > 2.

- one
- two
    - nested

Then:

1. first
2. second

> quoted

    indented <b>code</b>

---

![Alt text](/media/markdownx/a.png "Image title")
"""


def _page(text):
    page = Page.objects.create(
        title="T", slug="t", content=text, author=UserFactory(is_staff=True)
    )
    return reverse("pages:single", kwargs={"slug": page.slug})


def _program(text):
    return ProgramFactory(page_content=text).get_absolute_url()


def _book(text):
    return BookFactory(page_content=text).get_absolute_url()


def _challenge(text):
    return Challenge.objects.create(
        name="C", slug="c", description=text
    ).get_absolute_url()


SURFACES = [_page, _program, _book, _challenge]


def _content(client, surface, text):
    """The part of the page that comes from ``text``."""
    body = client.get(surface(f"STARTS\n\n{text}\n\nENDS")).content.decode()
    return body[body.index("<p>STARTS") : body.index("ENDS</p>")]


# --- The pages ----------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize("surface", SURFACES)
def test_active_content_is_dropped(client, surface):
    content = _content(client, surface, HOSTILE)
    assert not FORBIDDEN.search(content), content
    assert "raw link" in content and "styled" in content
    assert '<img src="x.png">' in content


@pytest.mark.django_db
@pytest.mark.parametrize("surface", SURFACES)
def test_simple_inline_html_is_kept(client, surface):
    content = _content(
        client,
        surface,
        'Do <strong>ten</strong> <em>slow</em> <a href="https://example.com/" v>reps</a>',
    )
    assert (
        "Do <strong>ten</strong> <em>slow</em> "
        '<a href="https://example.com/" rel="noopener noreferrer">reps</a>'
    ) in content


@pytest.mark.django_db
@pytest.mark.parametrize("surface", [_page, _program, _book])
def test_markdown_is_rendered(client, surface):
    content = _content(client, surface, MARKDOWN)
    for tag in "h1 h6 em strong code a br ul ol li blockquote pre hr img".split():
        assert f"<{tag}" in content, tag


@pytest.mark.django_db
def test_the_editor_preview_renders_like_the_pages(client):
    staff = UserFactory(is_staff=True)
    staff.user_permissions.add(Permission.objects.get(codename="change_page"))
    client.force_login(staff)
    response = client.post(
        reverse("markdownx_markdownify"), {"content": HOSTILE + MARKDOWN}
    )
    assert response.content.decode() == render_markdown(HOSTILE + MARKDOWN)


# --- The helper ---------------------------------------------------------------


def _normalised(markup):
    """Markup with the differences that don't change the page taken out."""
    markup = markup.replace(' rel="noopener noreferrer"', "").replace(" />", ">")
    return html.unescape(markup)


def test_markdown_output_is_unchanged_apart_from_link_rel():
    assert _normalised(render_markdown(MARKDOWN)) == _normalised(markdownify(MARKDOWN))


def test_link_targets_and_schemes():
    assert 'target="_blank"' in clean_html('<a href="/x" target="_blank">x</a>')
    assert "target" not in clean_html('<a href="/x" target="other">x</a>')
    assert 'href="mailto:a@example.com"' in clean_html(
        '<a href="mailto:a@example.com">x</a>'
    )
    assert "href" not in clean_html('<a href="ftp://example.com">x</a>')


def test_a_tag_may_span_lines():
    rendered = render_lines("a <strong>b\nc</strong> d")
    assert "<p>a <strong>b</strong></p>" in rendered
    assert "<p><strong>c</strong> d</p>" in rendered


# --- Names inside scripts and emails ------------------------------------------


def test_names_in_script_expressions_are_escaped_for_scripts():
    name = "O'Neil\\ </script>"
    body = render_to_string(
        "meso/deliver.html",
        {"athlete": {"name": name}, "deliver": {"block_name": "Block"}},
    )
    expression = re.search(r"x-text=\"(sending \? 'Deliv[^\"]*)\"", body)[1]
    assert html.unescape(expression).endswith(
        r"'Deliver block to O\u0027Neil\u005C \u003C/script\u003E'"
    )


@pytest.mark.django_db
@pytest.mark.parametrize("factory", [ProgramFactory, BookFactory])
def test_product_names_in_analytics_scripts_are_escaped_for_scripts(client, factory):
    product = factory(name="Back\\", status=factory._meta.model.PUBLIC)
    for url in (product.get_absolute_url(), reverse("products:store")):
        body = client.get(url).content.decode()
        assert r"item_name: 'Back\u005C'," in body, url


def test_the_order_email_escapes_names():
    context = {
        "product": "Push & <b>Pull</b>",
        "price": "1.00",
        "user": UserFactory.build(name="<i>N</i>"),
    }
    body = render_to_string("payments/email/order_confirmation.html", context)
    assert "Push &amp; &lt;b&gt;Pull&lt;/b&gt;" in body
    assert "&lt;i&gt;N&lt;/i&gt;" in body
    assert "<html" in body


# --- Nothing else outputs text unescaped --------------------------------------

# Reviewed uses: (file, what it uses) -> how many times. Add one only when the
# text cannot come from the database or a request.
REVIEWED = {
    # Help text written in form classes and password validators.
    ("templates/allauth/elements/fields.html", "|safe"): 2,
    ("rendering.py", "mark_safe("): 1,
}
TEMPLATE_PATTERNS = {
    "|safe": r"\|\s*safe(?:seq)?\b",
    "autoescape off": r"\{%-?\s*autoescape\s+off\b",
}
PYTHON_PATTERNS = {
    "mark_safe(": r"\bmark_safe\(",
    "SafeString(": r"\bSafe(?:String|Text)\(",
    "html_safe": r"\bhtml_safe\b",
    "autoescape=False": r"\bautoescape\s*=\s*False\b",
    "format_html with a built string": r"\bformat_html\(\s*(?:f[\"']|[\"'][^\"']*[\"']\s*[%.]|\w+\s*[,)+%])",
}


def _uses(paths, patterns):
    found = {}
    for path in paths:
        text = path.read_text()
        for name, pattern in patterns.items():
            if count := len(re.findall(pattern, text)):
                found[path.relative_to(PROJECT).as_posix(), name] = count
    return found


def test_every_unescaped_output_is_a_reviewed_one():
    """Text files are plain-text emails, where escaping would be wrong."""
    templates = [p for p in PROJECT.rglob("*.html") if "node_modules" not in p.parts]
    python = [
        p
        for p in PROJECT.rglob("*.py")
        if not {"tests", "migrations"} & set(p.relative_to(PROJECT).parts)
    ]
    assert len(templates) > 100 and len(python) > 100
    found = _uses(templates, TEMPLATE_PATTERNS) | _uses(python, PYTHON_PATTERNS)
    assert found == REVIEWED


def test_only_the_shared_helper_converts_markdown():
    users = [
        path.relative_to(PROJECT).as_posix()
        for path in PROJECT.rglob("*.py")
        if "tests" not in path.parts and "markdownify(" in path.read_text()
    ]
    assert users == ["rendering.py"]
