import logging
import os
import smtplib

import stripe
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import Permission
from django.contrib.contenttypes.models import ContentType
from django.http import Http404
from django.http.response import HttpResponse
from django.http.response import HttpResponseBadRequest
from django.http.response import JsonResponse
from django.shortcuts import get_object_or_404
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.text import slugify
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET
from django.views.generic.base import TemplateView

from store_project.payments.utils import int_to_price
from store_project.payments.utils import order_confirmation_email
from store_project.payments.utils import stripe_customer_get_or_create
from store_project.payments.utils import stripe_price_get_or_create
from store_project.products.models import Book
from store_project.products.models import Program

User = get_user_model()
logger = logging.getLogger(__name__)

# Shown to the customer when Checkout can't start; the cause goes to the logs.
CHECKOUT_ERROR_MESSAGE = "Could not start checkout. Please try again."


@require_GET
def login_to_purchase(request, product_type: str, product_slug: str):
    messages.error(request, "You must be logged in to purchase.")
    next_url = ""
    if product_type == "program":
        next_url = reverse("products:program_detail", args=[product_slug])
    elif product_type == "book":
        next_url = reverse("products:book_detail", args=[product_slug])
    else:
        redirect(f"{settings.LOGIN_URL}")
    return redirect(f"{settings.LOGIN_URL}?next={next_url}")


@csrf_exempt
@require_GET
def stripe_config(request):
    stripe_config = {"publicKey": settings.STRIPE_PUBLISHABLE_KEY}
    # turn this dict into JSON for JavaScript to use
    return JsonResponse(stripe_config, safe=False)


@csrf_exempt
@login_required
@require_GET
def create_checkout_session(request):
    """Checkout Session from Stripe API.

    A Checkout Session is the programmatic representation of what your
    customer sees when they’re redirected to the payment form.
    Src: https://stripe.com/docs/payments/checkout/accept-a-payment#create-a-checkout-session  # noqa: E501
    """
    domain_url = settings.DOMAIN_URL
    stripe.api_key = settings.STRIPE_SECRET_KEY
    product_type = request.GET.get("productType")
    product_slug = request.GET.get("productSlug")
    if product_type == "program":
        product = get_object_or_404(Program, slug=product_slug)
    elif product_type == "book":
        product = get_object_or_404(Book, slug=product_slug)
    else:
        return HttpResponseBadRequest("Unknown product type.")

    try:
        # Create a new Checkout Session for the order
        # For more, see https://stripe.com/docs/api/checkout/sessions/create
        line_items = []
        if product.stripe_price_id:
            line_items.append(
                {
                    # Use the Price ID we already have
                    "price": stripe_price_get_or_create(product),
                    "quantity": 1,
                },
            )
        else:
            line_items.append(
                {
                    # Generate a new Price in Stripe
                    "price_data": {
                        "currency": "usd",
                        "unit_amount": f"{int(product.price * 100)}",
                        "product_data": {
                            "name": f"{product.name}",
                        },
                    },
                    "quantity": 1,
                },
            )

        stripe_customer = stripe_customer_get_or_create(request.user)

        checkout_session = stripe.checkout.Session.create(
            customer=stripe_customer,
            client_reference_id=str(request.user.id),
            success_url=domain_url
            + "payments/success/?session_id={CHECKOUT_SESSION_ID}",
            cancel_url=domain_url + product.get_absolute_url()[1:],
            # No `payment_method_types`: API 2026-09-30.endive and later
            # reject it (#776). Checkout offers the payment methods enabled
            # in the Stripe Dashboard instead.
            mode="payment",
            line_items=line_items,
            allow_promotion_codes=True,
            metadata={
                "product_name": product.name,
                "product_type": product_type,
                "product_slug": product_slug,
                # add other pertinent links to download, etc...
            },
        )
        return JsonResponse(
            {"sessionId": checkout_session["id"], "url": checkout_session["url"]}
        )
    except Exception:
        # Every call in this block goes to Stripe, so a failure here is an
        # upstream one: log it (and so reach Sentry) and answer 502, never a
        # silent 200 (#776).
        logger.exception(
            "Stripe Checkout Session failed for user %s (%s %s)",
            request.user.pk,
            product_type,
            product_slug,
        )
        return JsonResponse({"error": CHECKOUT_ERROR_MESSAGE}, status=502)


@csrf_exempt
def stripe_webhook(request):
    print("[payments.views.stripe_webhook] BEGIN HANDLING WEBHOOKS")
    stripe.api_key = settings.STRIPE_SECRET_KEY
    endpoint_secret = os.environ.get("STRIPE_ENDPOINT_SECRET")
    payload = request.body
    signature_header = request.headers.get("stripe-signature")
    if signature_header is None:
        # Junk/scanner requests with no Stripe-Signature header would otherwise
        # raise a KeyError (500). Reject them cleanly instead.
        print("ERROR: Missing Stripe-Signature header")
        return HttpResponse(status=400)
    event = None

    try:
        event = stripe.Webhook.construct_event(
            payload, signature_header, endpoint_secret
        )
    except ValueError as e:
        print("ERROR: Invalid payload")
        print(f"ERROR: {e}")
        return HttpResponse(status=400)
    except stripe.error.SignatureVerificationError as e:
        print("ERROR: Invalid signature")
        print(f"ERROR: {e}")
        return HttpResponse(status=400)

    if event["type"] == "checkout.session.completed":
        checkout_session = event.data.object

        if checkout_session["mode"] != "payment":
            # Meso Pro subscriptions complete a Checkout Session too (#545)
            # and land on this same webhook; `/meso/billing/webhook/` handles
            # them via the `customer.subscription.*` events instead.
            logger.info(
                f"[payments.views.stripe_webhook] Ignoring non-payment session "
                f'"{checkout_session["mode"]}" (id={checkout_session["id"]}).'
            )
            return HttpResponse(status=200)

        print("[payments.views.stripe_webhook] Payment was successful.")

        metadata = checkout_session.metadata  # CLI test: {}
        if "product_name" not in metadata or "product_type" not in metadata:
            logger.warning(
                f"[payments.views.stripe_webhook] Payment session "
                f"{checkout_session['id']} has no product metadata; "
                "granting nothing."
            )
            return HttpResponse(status=200)

        try:
            user = User.objects.get(stripe_customer_id=checkout_session["customer"])
            # Current bug: if user changes email address in Stripe, it's not
            # changed in Django. So we're finding User object with
            # `stripe_customer_id` instead.
        except User.DoesNotExist:
            logger.error(
                f"[payments.views.stripe_webhook] No user with "
                f"stripe_customer_id={checkout_session['customer']!r} "
                f"(session={checkout_session['id']}); payment taken but "
                "nobody got the product."
            )
            return HttpResponse(status=200)

        print(f"[payments.views.stripe_webhook] User = {user}")

        product_name = metadata["product_name"]
        product_type = metadata["product_type"]

        model_by_product_type = {"program": Program, "book": Book}
        model = model_by_product_type.get(product_type)
        product = model.objects.filter(name=product_name).first() if model else None
        if product is None:
            logger.error(
                f"[payments.views.stripe_webhook] Unknown product "
                f"type={product_type!r} name={product_name!r} "
                f"(session={checkout_session['id']}); granting nothing."
            )
            return HttpResponse(status=200)

        print(f"[payments.views.stripe_webhook] Product = {product_name}")

        # give customer account permissions for purchased product
        try:
            permission = Permission.objects.get(name=f"Can view {product_name}")
        except Permission.DoesNotExist:
            permission = Permission.objects.create(
                codename=f"can_view_{slugify(product_name)}",
                name=f"Can view {product_name}",
                content_type=ContentType.objects.get_for_model(product.__class__),
            )
        user.user_permissions.add(permission)
        print(
            f'[payments.views.stripe_webhook] Permission "{permission.name}" given to {user.email}'  # noqa: E501
        )

        try:
            order_confirmation_email(checkout_session, product, user)
        except smtplib.SMTPException as e:
            logger.error(f"{e}")
            logger.error("Could not email order of {product_name} to {user.email}.")
            return HttpResponse(status=500)

        print(
            "[payments.views.stripe_webhook] Successful payment webhook handled properly."  # noqa: E501
        )
    return HttpResponse(status=200)


class SuccessView(TemplateView):
    template_name = "payments/success.html"

    def get(self, request, *args, **kwargs):
        # Without a Checkout Session id there is nothing to show (and Stripe
        # would reject the empty id): send the visitor home, no Stripe call.
        if not request.GET.get("session_id", "").strip():
            return redirect("/")
        try:
            return super().get(request, *args, **kwargs)
        except stripe.InvalidRequestError as e:
            # Stripe doesn't know this session id (typo, scanner, expired).
            logger.info("Stripe rejected success session_id: %s", e)
            raise Http404("Unknown checkout session.") from e

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        stripe.api_key = settings.STRIPE_SECRET_KEY
        session_id = self.request.GET["session_id"].strip()
        line_items = stripe.checkout.Session.list_line_items(session_id)  # dict
        context["products"] = []
        amount = 0
        for product in line_items.data:
            context["products"].append(product.description)  # str of title
            amount += product.amount_total
        context["amount"] = int_to_price(product.amount_total)  # in USD with 2 decimals
        return context
