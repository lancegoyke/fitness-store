import json
import logging
from unittest import mock

import pytest
import stripe
from django.contrib.messages import get_messages
from django.core import mail
from django.http import HttpResponseRedirect
from django.http import JsonResponse
from django.test import Client
from django.test import RequestFactory
from stripe.params.checkout import SessionCreateParams

from store_project.payments import views
from store_project.products.models import Program
from store_project.users.models import User

pytestmark = pytest.mark.django_db


def test_login_before_purchase_view(program: Program):
    response = Client().get(f"/payments/login-to-purchase/program/{program.slug}/")
    messages = list(get_messages(response.wsgi_request))

    assert len(messages) == 1
    assert str(messages[0]) == "You must be logged in to purchase."
    assert response.status_code == 302
    assert response.url == f"/accounts/login/?next=/programs/{program.slug}/"
    assert isinstance(response, HttpResponseRedirect)


def test_stripe_config_view():
    response = Client().get("/payments/config/")
    assert response.status_code == 200
    assert isinstance(response, JsonResponse)
    assert b"publicKey" in response.content


def test_create_checkout_session_view(user: User, program: Program, rf: RequestFactory):
    request = rf.get(
        f"/payments/create-checkout-session/?productSlug={program.slug}&productType=program"  # noqa: E501
    )
    request.user = user
    response = views.create_checkout_session(request)
    assert response.status_code == 200
    assert isinstance(response, JsonResponse)
    assert b"sessionId" in response.content


# ---------------------------------------------------------------------------
# create_checkout_session (#776). stripe-python 17 pins API 2026-11-18.endive,
# which answers a Checkout Session create carrying `payment_method_types` with
# a 400. The view used to swallow that into a 200 `{"error": ...}`, so store
# checkout failed for every customer without a log line or a Sentry event.
# ---------------------------------------------------------------------------

CHECKOUT_URL = "https://checkout.stripe.com/c/pay/cs_test_776"


def _create_checkout_session(rf: RequestFactory, user: User, program: Program):
    request = rf.get(
        "/payments/create-checkout-session/",
        {"productSlug": program.slug, "productType": "program"},
    )
    request.user = user
    return views.create_checkout_session(request)


def _patch_session_create(**kwargs):
    kwargs.setdefault("return_value", {"id": "cs_test_776", "url": CHECKOUT_URL})
    return mock.patch(
        "store_project.payments.views.stripe.checkout.Session.create", **kwargs
    )


def test_create_checkout_session_omits_payment_method_types(
    user: User, program: Program, rf: RequestFactory
):
    with _patch_session_create() as create:
        response = _create_checkout_session(rf, user, program)

    assert response.status_code == 200
    create.assert_called_once()
    assert "payment_method_types" not in create.call_args.kwargs


def test_create_checkout_session_passes_only_params_the_api_accepts(
    user: User, program: Program, rf: RequestFactory
):
    """Every keyword is a create param of the API version stripe-python pins.

    The next stripe-python major pins a newer API version; if that version
    drops another param we pass, this fails on the Dependabot PR instead of
    at checkout.
    """
    with _patch_session_create() as create:
        _create_checkout_session(rf, user, program)

    accepted = (
        SessionCreateParams.__required_keys__ | SessionCreateParams.__optional_keys__
    )
    assert set(create.call_args.kwargs) <= accepted


def test_create_checkout_session_returns_the_hosted_checkout_url(
    user: User, program: Program, rf: RequestFactory
):
    """payments.js redirects to `url`: Stripe.js dropped redirectToCheckout."""
    with _patch_session_create():
        response = _create_checkout_session(rf, user, program)

    assert response.status_code == 200
    assert json.loads(response.content) == {
        "sessionId": "cs_test_776",
        "url": CHECKOUT_URL,
    }


def test_create_checkout_session_stripe_error_is_logged_and_not_200(
    user: User, program: Program, rf: RequestFactory, caplog
):
    error = stripe.InvalidRequestError(
        "The `payment_method_types` parameter is no longer supported when "
        "creating a Checkout Session.",
        "payment_method_types",
    )
    with (
        _patch_session_create(side_effect=error),
        caplog.at_level(logging.ERROR, logger="store_project.payments.views"),
    ):
        response = _create_checkout_session(rf, user, program)

    assert response.status_code == 502
    assert json.loads(response.content) == {"error": views.CHECKOUT_ERROR_MESSAGE}
    [record] = [r for r in caplog.records if r.name == "store_project.payments.views"]
    assert record.levelno == logging.ERROR
    assert record.exc_info[1] is error


def test_stripe_webhook_view_missing_signature(rf: RequestFactory):
    """A request with no Stripe-Signature header is rejected with 400, not a 500."""
    request = rf.get("/payments/webhook/")
    response = views.stripe_webhook(request)
    assert response.status_code == 400


# ---------------------------------------------------------------------------
# checkout.session.completed (#545) — a Meso Pro *subscription* Checkout
# Session also completes and lands here, and a `payment` session can arrive
# with no product metadata (or an unknown customer, or a stale product name).
# None of those should fall back to the "Test Program" test defaults.
#
# Real events are built with `stripe.Event.construct_from` so the view sees
# genuine `stripe.StripeObject` instances (no `.get()`, KeyError/AttributeError
# on a missing key) -- the same style as
# `meso/tests/test_billing_stripe.py::_real_sub_event`.
# ---------------------------------------------------------------------------


def _checkout_event(
    *,
    mode="payment",
    customer="cus_test",
    metadata=None,
    amount_total=1100,
    session_id="cs_test_123",
    subscription=None,
):
    obj = {
        "id": session_id,
        "object": "checkout.session",
        "mode": mode,
        "customer": customer,
        "amount_total": amount_total,
        "metadata": metadata if metadata is not None else {},
    }
    if subscription is not None:
        obj["subscription"] = subscription
    event = stripe.Event.construct_from(
        {
            "id": "evt_test",
            "object": "event",
            "type": "checkout.session.completed",
            "data": {"object": obj},
        },
        "sk_test",
    )
    assert type(event["data"]["object"]) is stripe.checkout.Session
    return event


def _post_webhook(event):
    with mock.patch(
        "store_project.payments.views.stripe.Webhook.construct_event",
        return_value=event,
    ):
        return Client().post(
            "/payments/webhook/",
            data=b"{}",
            content_type="application/json",
            HTTP_STRIPE_SIGNATURE="t=1,v1=test",
        )


def test_stripe_webhook_ignores_subscription_mode_sessions(user: User):
    """A Meso Pro subscription Checkout Session completes here too (#545)."""
    user.stripe_customer_id = "cus_meso_pro"
    user.save(update_fields=["stripe_customer_id"])
    event = _checkout_event(
        mode="subscription",
        customer="cus_meso_pro",
        subscription="sub_meso_1",
    )

    response = _post_webhook(event)

    assert response.status_code == 200
    assert not user.user_permissions.exists()
    assert not Program.objects.filter(name="Test Program").exists()
    assert mail.outbox == []


def test_stripe_webhook_payment_session_without_metadata_grants_nothing(user: User):
    user.stripe_customer_id = "cus_no_metadata"
    user.save(update_fields=["stripe_customer_id"])
    event = _checkout_event(mode="payment", customer="cus_no_metadata", metadata={})

    response = _post_webhook(event)

    assert response.status_code == 200
    assert not user.user_permissions.exists()
    assert not Program.objects.filter(name="Test Program").exists()
    assert mail.outbox == []


def test_stripe_webhook_payment_session_grants_and_emails_for_known_product(
    user: User, program: Program
):
    user.stripe_customer_id = "cus_known_product"
    user.save(update_fields=["stripe_customer_id"])
    event = _checkout_event(
        mode="payment",
        customer="cus_known_product",
        metadata={
            "product_name": program.name,
            "product_type": "program",
            "product_slug": program.slug,
        },
    )

    response = _post_webhook(event)

    assert response.status_code == 200
    assert user.user_permissions.filter(name=f"Can view {program.name}").exists()
    assert len(mail.outbox) == 1
    assert mail.outbox[0].subject == "Your order was successful!"
    assert mail.outbox[0].to == [user.email]


def test_stripe_webhook_payment_session_unknown_customer_creates_no_user(
    program: Program,
):
    user_count = User.objects.count()
    event = _checkout_event(
        mode="payment",
        customer="cus_does_not_exist",
        metadata={
            "product_name": program.name,
            "product_type": "program",
            "product_slug": program.slug,
        },
    )

    response = _post_webhook(event)

    assert response.status_code == 200
    assert User.objects.count() == user_count
    assert not User.objects.filter(email="lancegoyke@gmail.com").exists()
    assert mail.outbox == []


def test_stripe_webhook_payment_session_unknown_product_grants_nothing(user: User):
    user.stripe_customer_id = "cus_unknown_product"
    user.save(update_fields=["stripe_customer_id"])
    program_count = Program.objects.count()
    event = _checkout_event(
        mode="payment",
        customer="cus_unknown_product",
        metadata={
            "product_name": "Does Not Exist",
            "product_type": "program",
            "product_slug": "does-not-exist",
        },
    )

    response = _post_webhook(event)

    assert response.status_code == 200
    assert Program.objects.count() == program_count
    assert not user.user_permissions.exists()
    assert mail.outbox == []


# ---------------------------------------------------------------------------
# Scanner-triggered 500s (Sentry MASTERING-FITNESS-6E/6F/6G). Bad input must
# answer 4xx and never reach Stripe.
# ---------------------------------------------------------------------------


def _checkout_get(user: User, **params):
    client = Client(raise_request_exception=False)
    client.force_login(user)
    with _patch_session_create() as create:
        response = client.get("/payments/create-checkout-session/", params)
    return response, create


def test_create_checkout_session_unknown_program_is_404(user: User):
    response, create = _checkout_get(
        user, productType="program", productSlug="no-such-program"
    )
    assert response.status_code == 404
    create.assert_not_called()


def test_create_checkout_session_unknown_book_is_404(user: User):
    response, create = _checkout_get(
        user, productType="book", productSlug="no-such-book"
    )
    assert response.status_code == 404
    create.assert_not_called()


@pytest.mark.parametrize("params", [{}, {"productType": "bogus", "productSlug": "x"}])
def test_create_checkout_session_bad_product_type_is_400(user: User, params):
    response, create = _checkout_get(user, **params)
    assert response.status_code == 400
    create.assert_not_called()


def test_create_checkout_session_logged_out_still_redirects_to_login():
    client = Client(raise_request_exception=False)
    response = client.get(
        "/payments/create-checkout-session/",
        {"productType": "program", "productSlug": "nope"},
    )
    assert response.status_code == 302
    assert response.url.startswith("/accounts/login/")


def _patch_list_line_items(**kwargs):
    return mock.patch(
        "store_project.payments.views.stripe.checkout.Session.list_line_items",
        **kwargs,
    )


@pytest.mark.parametrize("query", ["", "?session_id=", "?session_id=%20"])
def test_success_view_without_session_id_redirects_and_skips_stripe(query):
    client = Client(raise_request_exception=False)
    with _patch_list_line_items() as list_line_items:
        response = client.get(f"/payments/success/{query}")
    assert response.status_code == 302
    assert response.url == "/"
    list_line_items.assert_not_called()


def test_success_view_stripe_rejected_session_id_is_404():
    client = Client(raise_request_exception=False)
    error = stripe.InvalidRequestError("No such checkout.session: 'x'", "session")
    with _patch_list_line_items(side_effect=error):
        response = client.get("/payments/success/?session_id=cs_test_missing")
    assert response.status_code == 404


def test_success_view_renders_line_items():
    client = Client(raise_request_exception=False)
    item = mock.Mock(description="Big Program", amount_total=1999)
    with _patch_list_line_items(return_value=mock.Mock(data=[item])):
        response = client.get("/payments/success/?session_id=cs_test_ok")
    assert response.status_code == 200
    assert b"Big Program" in response.content
