"""Every view that accepts a POST has a decision about demo sessions.

A failure here means a view was added (or renamed). Decide whether a public-demo
account may use it, enforce that (``demo_accounts.py`` explains how), then list
it below.

These tests can't see a view that changes state on a GET, nor a class-based view
that handles a POST in ``dispatch`` without defining ``post``. Decide on those by
hand (``demo_accounts.REFUSED_PAGES`` and ``REFUSED_MESO_VIEWS`` cover any method).
"""

import pytest
from django.urls import URLPattern
from django.urls import get_resolver

from store_project.meso.demo_accounts import OPEN_ACCOUNT_VIEWS
from store_project.meso.demo_accounts import OPEN_POSTS
from store_project.meso.demo_accounts import REFUSED_MESO_VIEWS
from store_project.meso.demo_accounts import _is_refused

#: Outside /meso/. The middleware refuses these because nothing opens them.
REFUSED_ELSEWHERE = {
    "account_change_password",
    "account_confirm_login_code",
    "account_confirm_reauthentication_code",
    "account_email",
    "account_reauthenticate",
    "account_request_reauthentication_code",
    "account_reset_password",
    "account_set_password",
    "google_login_by_token",
    "mfa_add_webauthn",
    "mfa_edit_webauthn",
    "mfa_generate_recovery_codes",
    "mfa_reauthenticate",
    "mfa_reauthenticate_webauthn",
    "mfa_remove_webauthn",
    "socialaccount_connections",
    "admin_honeypot:index",
    "challenges:challenge_create",
    "challenges:challenge_detail",
    "markdownx_markdownify",
    "markdownx_upload",
    "users:update",
    # Called by other servers, which have no demo session.
    "payments:webhook",
    "ses_bounce",
    "ses_events",
    # Pages that ignore the method; a demo can still read them.
    "cardio:create",
    "challenges:challenge_filtered_list",
    "challenges:challenge_tag_filtered_list",
    "challenges:challenge_tag_list",
    "django.contrib.sitemaps.views.sitemap",
    "feed:rss",
    "pages:timer",
    "passkey_required",
}
#: allauth's redirects from its old addresses, which have no names.
UNNAMED = "accounts/social/"

#: The demo itself: works on the demo's own data and reaches nobody else.
MESO_OPEN = {
    "meso:api_batch_apply",
    "meso:api_batch_dismiss",
    "meso:api_cell_line_write",
    "meso:api_change_status",
    "meso:api_coach_set_one_rm",
    "meso:api_exercise_slot_patch",
    "meso:api_mesocycle_name",
    "meso:api_plan_deliver",  # delivers in the demo; notifies nobody
    "meso:api_plan_redo",
    "meso:api_plan_title",
    "meso:api_plan_undo",
    "meso:api_prescription_delete",
    "meso:api_prescription_fill",
    "meso:api_prescription_patch",
    "meso:api_prescription_skip",
    "meso:api_session_add",
    "meso:api_session_add_exercise",
    "meso:api_session_delete",
    "meso:api_session_log_date",
    "meso:api_session_reorder",
    "meso:api_session_slot_name",
    "meso:api_week_add",
    "meso:api_week_delete",
    "meso:api_week_reorder_sessions",
    "meso:athlete_cell_write",
    "meso:athlete_contraindication_add",
    "meso:athlete_contraindication_clear",
    "meso:athlete_label",
    "meso:athlete_log_session",
    "meso:athlete_record",
    "meso:athlete_set_one_rm",
    "meso:coach_invite_revoke",
    "meso:demo_clear",
    "meso:demo_load",
    "meso:demo_opened",
    "meso:invite_accept",
    "meso:invite_decline",
    "meso:plan_batch_deliver",
    "meso:plan_create",  # drafting with the agent is refused inside
    "meso:plan_save_as_template",
    "meso:push_unsubscribe",
    "meso:relationship_end",
    "meso:relationship_leave",
    "meso:relationship_reinvite",
    "meso:relationship_restore",
    "meso:request_withdraw",
    "meso:roster_add_self",
    "meso:sandbox_enter",
    "meso:settings",
    "meso:template_create",
    "meso:template_use",
    "meso:tour_skip",
    "meso:tour_state",
    "meso:track_beacon",  # drops events from demo accounts
    # Authorised by a token or signature in the request, never by the session.
    "meso:billing_webhook",
    "meso:unsubscribe_delivery_email",
    "meso_mcp",
    "meso_mcp_slash",
    "oauth2_provider:dcr-register",
    "oauth2_provider:revoke-token",
    "oauth2_provider:token",
}
#: Refused by a check in the view (or in what it calls), not by the middleware.
MESO_REFUSED_IN_VIEW = {
    "meso:api_plan_agent",
    "meso:athlete_request_coach",
    "meso:billing_portal",
    "meso:billing_start_trial",
    "meso:billing_subscribe",
    "meso:coach_invite",
    "meso:coach_invite_resend",
    "meso:invite_claim",  # signs the demo out first
    "oauth2_provider:authorize",
}

WRITES = {"POST", "PUT", "PATCH", "DELETE"}


def _accepts_writes(view):
    """False only when the view is known to refuse every state-changing method."""
    view_class = getattr(view, "view_class", None)
    if view_class is not None:
        return any(hasattr(view_class, method.lower()) for method in WRITES)
    while view is not None:
        code = getattr(view, "__code__", None)
        if code and "request_method_list" in code.co_freevars:  # require_http_methods
            cell = view.__closure__[code.co_freevars.index("request_method_list")]
            return bool(WRITES & set(cell.cell_contents))
        view = getattr(view, "__wrapped__", None)
    return True


def _walk(patterns, path="", namespace=""):
    for item in patterns:
        here = path + str(item.pattern)
        if isinstance(item, URLPattern):
            yield here, namespace + (item.name or ""), item.callback
        else:
            inner = f"{namespace}{item.namespace}:" if item.namespace else namespace
            yield from _walk(item.url_patterns, here, inner)


def _write_views():
    """{name: path} of the views that take a write, staff admin aside."""
    return {
        name or path: path
        for path, name, view in _walk(get_resolver().url_patterns)
        if _accepts_writes(view) and not path.startswith("backside/")
    }


def _split():
    views = _write_views()
    meso = {name for name, path in views.items() if path.startswith("meso/")}
    return meso, set(views) - meso


def test_every_view_outside_meso_has_a_decision():
    names = {name for name in _split()[1] if not name.startswith(UNNAMED)}
    open_views = OPEN_POSTS | OPEN_ACCOUNT_VIEWS
    assert not open_views & REFUSED_ELSEWHERE
    assert names - open_views == REFUSED_ELSEWHERE


def test_every_view_inside_meso_has_exactly_one_decision():
    names = _split()[0]
    refused = REFUSED_MESO_VIEWS & names
    assert not MESO_OPEN & MESO_REFUSED_IN_VIEW
    assert not refused & (MESO_OPEN | MESO_REFUSED_IN_VIEW)
    assert names == MESO_OPEN | MESO_REFUSED_IN_VIEW | refused


@pytest.mark.parametrize("name", sorted(REFUSED_ELSEWHERE))
def test_the_middleware_refuses_those_it_should(rf, name):
    assert _is_refused(rf.post("/" + _write_views()[name]), name)


@pytest.mark.parametrize("method", ["post", "put", "patch", "delete"])
@pytest.mark.parametrize("path", ["/something-new/", "/backside/", "/accounts/new/"])
def test_a_view_nobody_decided_on_is_refused(rf, method, path):
    assert _is_refused(getattr(rf, method)(path), "something_new")


def test_reading_an_ordinary_page_is_not(rf):
    assert not _is_refused(rf.get("/something-new/"), "something_new")


def test_no_open_name_is_stale():
    everything = {name for _, name, _ in _walk(get_resolver().url_patterns)}
    assert OPEN_POSTS | OPEN_ACCOUNT_VIEWS | REFUSED_MESO_VIEWS <= everything
