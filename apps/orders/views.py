import logging
from decimal import InvalidOperation

from django.conf import settings
from django.db import transaction
from django.db.models import F
from django.core.mail import EmailMultiAlternatives
from django.http import HttpResponse, JsonResponse
from django.template.loader import render_to_string
from django.utils.html import strip_tags
from django.views.decorators.csrf import csrf_exempt

from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import AllowAny
from rest_framework import status
from .serializers import BqOrderSerializer
from .models import BqOrder, CheckoutPayment, StripeWebhookEvent
from . import line_cap, order_items, payment_verification, sim_fulfilment, status_access
from .pricing import CheckoutError, money, price_cart
from apps.add_line.services import capacity
from apps.coupons.models import Coupon, CouponUsage
from apps.payment_methods import services as payment_methods
from apps.payment_methods.models import PaymentMethodSetup
from collections import defaultdict

import stripe

from core.notify import notify_team_of_purchase
from core.stripe_compat import to_plain

logger = logging.getLogger("apps.orders")


def _send_checkout_receipt(payment):
    """Send order confirmation / receipt email to the customer."""
    if not payment.email:
        return
    try:
        data = payment.payload or {}
        billing = data.get("billingAddress", {})
        cart = data.get("cart", [])
        customer_name = f"{billing.get('firstName', '')} {billing.get('lastName', '')}".strip() or "Customer"

        cart_items = []
        for item in cart:
            cart_items.append({
                "name": item.get("title") or item.get("name") or "Item",
                "qty": item.get("quantity", 1),
                "price": f"£{float(item.get('price', 0)):.2f}",
                "line_total": f"£{float(item.get('price', 0)) * int(item.get('quantity', 1)):.2f}",
            })

        ctx = {
            "customer_name": customer_name,
            "order_ref": payment.order_ref,
            "cart_items": cart_items,
            "total": f"£{payment.amount_pence / 100:.2f}",
            "email": payment.email,
            "created_at": payment.created_at.strftime("%d %b %Y, %H:%M"),
        }

        html_body = render_to_string("emails/checkout_receipt.html", ctx)
        text_body = strip_tags(html_body)
        from_email = getattr(settings, "DEFAULT_FROM_EMAIL", None) or "noreply@zoikomobile.co.uk"

        msg = EmailMultiAlternatives(
            subject=f"Zoiko Mobile — Order Confirmation {payment.order_ref}",
            body=text_body,
            from_email=from_email,
            to=[payment.email],
        )
        msg.attach_alternative(html_body, "text/html")
        msg.send()
        logger.info("Receipt email sent to %s for order %s", payment.email, payment.order_ref)
    except Exception:
        logger.exception("Failed to send receipt email for %s", payment.order_ref)


def _notify_team_of_checkout(payment):
    """Tell the Zoiko team a website checkout was paid (best effort, never raises)."""
    try:
        data = payment.payload or {}
        items = []
        for item in data.get("cart", []) or []:
            try:
                qty = int(item.get("quantity", 1))
                price = float(item.get("price", 0))
            except (TypeError, ValueError):
                qty, price = 1, 0.0
            name = item.get("title") or item.get("name") or "Item"
            items.append(f"{name} x {qty} - £{price * qty:.2f}")
        notify_team_of_purchase(
            "Website checkout",
            payment.order_ref,
            payment.email,
            f"£{payment.amount_pence / 100:.2f}",
            items=items,
            billing=data.get("billingAddress"),
            shipping=data.get("shippingAddress"),
        )
    except Exception:
        logger.exception("Could not build purchase alert for %s", payment.order_ref)


class BqOrderCreateAPIView(APIView):
    def post(self, request):
        serializer = BqOrderSerializer(
            data={"raw_data": request.data}
        )

        if serializer.is_valid():
            serializer.save()
            return Response(
                {"success": True, "message": "Order saved successfully"},
                status=status.HTTP_201_CREATED
            )

        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class BqUserGroupedOrdersAPIView(APIView):
    """
    POST BODY:
    {
        "logged_user": "user@example.com"
    }
    """

    def post(self, request):
        logged_user = request.data.get("logged_user")

        if not logged_user:
            return Response({
                "status": False,
                "message": "logged_user is required"
            }, status=status.HTTP_400_BAD_REQUEST)

        orders = BqOrder.objects.all().order_by("-id")

        grouped_data = defaultdict(lambda: defaultdict(list))

        for order in orders:
            data = order.raw_data  # already dict

            billing = data.get("billingAddress", {})
            order_email = billing.get("email", "")

            if order_email != logged_user:
                continue

            cart = data.get("cart", [])
            totals = data.get("totals", {})

            grouped_data[order_email][str(order.id)].append({
                "order_db_id": order.id,
                "bequick_order_id": data.get("bequick_order_id"),
                "subscriber_id": data.get("subscriber_id"),
                "total": totals.get("total"),
                "subtotal": totals.get("subtotal"),
                "shipping": totals.get("shipping"),
                "discount": totals.get("discount"),
                "payment_method": data.get("paymentMethod"),
                "cart": cart,
                "created_at": order.created_at.strftime("%Y-%m-%d %H:%M:%S"),
            })

        return Response({
            "status": True,
            "logged_user": logged_user,
            "groups": grouped_data
        })


# ── Checkout: create PaymentIntent (server-side, source of truth) ────────

class CheckoutCreateIntentView(APIView):
    """POST /api/v1/checkout/create-intent/

    Creates a CheckoutPayment row (holds full cart/billing payload) and a
    Stripe PaymentIntent. Only order_ref goes into Stripe metadata — the
    full payload lives in our DB, looked up by the webhook after payment.

    Request body: { total, cart, couponCode?, billingAddress, shippingAddress,
                    paymentMethodId?, saveCard?, saveCardConsentVersion? }
    (`subtotal` / `discountAmount` may still be sent but are ignored.)
    Send `Authorization: Token …` when logged in; it is required for public
    sector / student plans, for coupons and for saved cards.
    Response: { clientSecret, order_ref, totals }

    Saved cards (apps/payment_methods, logged in only):
      * paymentMethodId — pay with one of the customer's saved cards. The card
        is set on the PaymentIntent here; the browser only confirms it
        (stripe.confirmCardPayment(clientSecret)), so it can't swap cards.
      * saveCard: true + saveCardConsentVersion — save the new card once paid.

    Prices, the coupon discount and the total are worked out on the server
    (apps/orders/pricing.py). `total` is what the customer saw: if it differs
    from ours we refuse with 409 PRICE_CHANGED and nothing is charged.

    Five-line account limit (apps/orders/line_cap.py, when switched on): a
    logged-in buyer's plan lines are checked and reserved before any payment.
    A basket that doesn't fit is refused as a whole with 409
    { code: "LINE_LIMIT_EXCEEDED", message, limit, occupied, remaining, requested }
    and nothing is created or charged; the customer edits the basket and retries.
    Guests: an eSIM (or a plan line that isn't clearly a physical SIM) in the
    basket → 401 LOGIN_REQUIRED { reason: "esim" } — on unless explicitly
    switched off (CTO V1.4 §6.1, fails closed). When switched on, more than 5
    SIM lines in one guest order → 409 GUEST_LINE_LIMIT_EXCEEDED { limit, requested }.
    """
    permission_classes = [AllowAny]

    def post(self, request):
        data = request.data or {}

        try:
            client_total = money(data.get("total"))
        except (InvalidOperation, TypeError, ValueError):
            client_total = None
        if client_total is None or client_total <= 0:
            return Response(
                {"error": "Invalid total amount", "code": "TOTAL_INVALID", "message": "Invalid total amount"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        coupon_code = data.get("couponCode") or data.get("coupon_code") or ""
        try:
            priced = price_cart(data.get("cart"), request.user, coupon_code)
        except CheckoutError as exc:
            return Response(exc.as_dict(), status=exc.http_status)

        if priced.total <= 0:
            message = "There's nothing to pay for this order."
            return Response(
                {"error": message, "code": "TOTAL_INVALID", "message": message},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if priced.total != client_total:
            message = "Prices in your cart have changed. Please review your order."
            return Response(
                {
                    "error": message,
                    "code": "PRICE_CHANGED",
                    "message": message,
                    "totals": priced.totals(),
                    "lines": priced.summary_lines(),
                },
                status=status.HTTP_409_CONFLICT,
            )

        try:
            card_plan = payment_methods.plan_checkout(
                request.user,
                payment_method_id=data.get("paymentMethodId"),
                save_card=data.get("saveCard") is True,
                consent_version=data.get("saveCardConsentVersion"),
            )
        except payment_methods.PaymentMethodError as exc:
            return Response({"error": exc.message, "code": exc.code, "message": exc.message}, status=exc.status)

        # Five-line account limit (CTO addendum 3 Dec 2026): check and reserve
        # the whole basket before any order row or Stripe payment exists.
        order_ref = CheckoutPayment.new_order_ref()
        try:
            line_cap.check_guest_basket(request.user, priced.lines)
        except line_cap.GuestBasketRefused as exc:
            return Response(exc.as_dict(), status=exc.http_status)
        try:
            reserved = line_cap.reserve(request.user, priced.lines, order_ref)
        except line_cap.LineLimitExceeded as exc:
            # Audited, not emailed (CTO V1.4 §6.2); unusual volume escalates.
            capacity.record_refusal(request.user, capacity.ROUTE_WEBSITE_CHECKOUT, exc.usage, exc.requested)
            return Response(exc.as_dict(), status=status.HTTP_409_CONFLICT)

        billing = data.get("billingAddress") or {}
        email = (billing.get("email") or "").strip()

        # Store our verified lines and totals, not the browser's prices: the
        # receipt, team alert and order rows are all built from this payload.
        payload = {
            **data,
            "cart": priced.lines,
            "totals": priced.totals(),
            "subtotal": float(priced.subtotal),
            "discountAmount": float(priced.discount),
            "total": float(priced.total),
            "coupon": (
                {"id": priced.coupon.pk, "code": priced.coupon.slug, "discount": str(priced.discount)}
                if priced.coupon
                else None
            ),
        }
        for key in ("couponCode", "coupon_code", "paymentMethodId", "saveCard", "saveCardConsentVersion"):
            payload.pop(key, None)

        try:
            payment = CheckoutPayment.objects.create(
                order_ref=order_ref,
                email=email,
                user=request.user if request.user.is_authenticated else None,
                amount_pence=int(priced.total * 100),
                currency="gbp",
                payload=payload,
                saved_payment_method=card_plan.payment_method if card_plan else None,
            )
        except Exception:
            if reserved:
                line_cap.release(order_ref, "order_not_created")
            raise

        key = getattr(settings, "STRIPE_SECRET_KEY", "") or ""
        if not key:
            payment.status = CheckoutPayment.STATUS_FAILED
            payment.save(update_fields=["status"])
            if reserved:
                line_cap.release(order_ref, "payments_not_configured")
            return Response({"error": "Payments are not configured."}, status=status.HTTP_503_SERVICE_UNAVAILABLE)

        stripe.api_key = key

        try:
            intent = stripe.PaymentIntent.create(**payment_methods.apply_plan({
                "amount": payment.amount_pence,
                "currency": payment.currency,
                "automatic_payment_methods": {"enabled": True},
                "receipt_email": email or None,
                "metadata": {"order_ref": payment.order_ref, "source": "zoiko_checkout"},
                "idempotency_key": f"checkout-intent-{payment.order_ref}",
            }, card_plan))
        except Exception as exc:
            payment.status = CheckoutPayment.STATUS_FAILED
            payment.save(update_fields=["status"])
            if reserved:
                # The browser never gets a client secret, so nothing can be
                # paid on this checkout: its slots can safely go back.
                line_cap.release(order_ref, "payment_not_started")
            logger.exception("Checkout PaymentIntent creation failed for %s", payment.order_ref)
            return Response({"error": f"Payment initialization failed: {exc}"}, status=status.HTTP_502_BAD_GATEWAY)

        payment.stripe_payment_intent_id = intent.id
        # Order-bound credential for the status lookups (Returns Addendum Q5).
        status_token = status_access.issue(payment)
        payment.save(update_fields=["stripe_payment_intent_id", "status_token_hash", "status_token_expires_at"])
        payment_methods.record_checkout_save(
            request.user, card_plan, intent.id,
            source=PaymentMethodSetup.Source.CHECKOUT,
            ip_address=request.META.get("REMOTE_ADDR"),
            user_agent=request.META.get("HTTP_USER_AGENT", ""),
        )

        return Response({
            "clientSecret": intent.client_secret,
            "order_ref": payment.order_ref,
            # Send back as the X-Checkout-Status-Token header when polling
            # checkout/order-status/ and checkout/confirm/ (never in the URL).
            "statusToken": status_token,
            "totals": priced.totals(),
        })


# ── Checkout: poll order status after payment (used by success screen) ───

class CheckoutOrderStatusView(APIView):
    """GET /api/v1/checkout/order-status/<order_ref>/

    The frontend polls this after stripe.confirmPayment() succeeds, waiting for
    the WEBHOOK (not the browser) to have processed the order.

    Needs the order's credential from create-intent in the
    `X-Checkout-Status-Token` header (Returns Addendum Q5, status_access.py).
    Wrong/expired credential, or an unknown reference → 404 {"found": false}.
    No credential → answered only while CHECKOUT_STATUS_LEGACY_ACCESS_ENABLED
    is on (rollout), in exactly the old shape — including the Stripe
    PaymentIntent ID, because the live page uses it to decide whether to call
    checkout/confirm/. A request WITH a valid credential never gets the ID; it
    disappears entirely once legacy access is switched off.
    """
    permission_classes = [AllowAny]

    def get(self, request, order_ref):
        payment, scoped = status_access.resolve(request, order_ref)
        if payment is None:
            return Response({"found": False}, status=status.HTTP_404_NOT_FOUND)

        body = {
            "found": True,
            "order_ref": payment.order_ref,
            "status": payment.status,        # pending | paid | failed
            "processed": payment.processed,  # true once order rows exist
        }
        if not scoped:  # legacy rollout only: unchanged response for the current page
            body["stripe_payment_intent_id"] = payment.stripe_payment_intent_id or ""
        # SIM activation on Transatel: "" (no SIM plans / older order) |
        # pending | processing | done | failed | needs_review | manual.
        body["sim_status"] = payment.sim_status
        return Response(body)


class ConfirmCheckoutView(APIView):
    """POST /api/v1/checkout/confirm/  — READ-ONLY (CTO directive v1.3, U4/G1)

    The checkout page calls this after Stripe payment. It used to mark the
    order paid on the browser's word (any succeeded PaymentIntent was
    accepted, even one paying another order). It now only REPORTS the order's
    state: the order becomes paid when the signed Stripe webhook (or the
    safety job) has checked the order's own pinned payment with Stripe —
    see `payment_verification`.

    Request: { order_ref, payment_intent_id? }  (payment_intent_id is ignored)
    Response keeps its old shape so the current page works unchanged:
        { success, order_ref, processed, status }
    `processed` turns true once the webhook has handled the payment; the page
    can keep polling GET checkout/order-status/<order_ref>/ until then.

    Same credential rule as order-status (header, or `status_token` in the
    body); a refused credential looks exactly like an unknown order.
    """
    permission_classes = [AllowAny]

    def post(self, request):
        order_ref = (request.data.get("order_ref") or "").strip()
        if not order_ref:
            return Response({"success": False, "message": "order_ref is required."}, status=400)

        payment, _scoped = status_access.resolve(request, order_ref)
        if not payment:
            return Response({"success": False, "message": "Order not found."}, status=404)

        if payment.status == CheckoutPayment.STATUS_FAILED:
            return Response({
                "success": False, "order_ref": payment.order_ref, "processed": payment.processed,
                "status": payment.status, "message": "Payment not completed.",
            })
        return Response({
            "success": True,
            "order_ref": payment.order_ref,
            "processed": payment.processed,
            "status": payment.status,
        })

def _record_coupon_usage(payment: CheckoutPayment):
    coupon = (payment.payload or {}).get("coupon") or {}
    if not coupon.get("id"):
        return
    try:
        CouponUsage.objects.create(
            coupon_id=coupon["id"], user=payment.user, order_id=payment.order_ref
        )
        Coupon.objects.filter(pk=coupon["id"]).update(used_count=F("used_count") + 1)
    except Exception:
        logger.exception("Could not record coupon usage for %s", payment.order_ref)


def _process_checkout_payment(payment: CheckoutPayment):
    """Split the paid cart into SIM orders + BqOrders, send the receipt, and
    start activating the SIMs on Transatel (apps/orders/sim_fulfilment.py).

    Called only after `payment_verification.confirm_paid` has checked the
    payment with Stripe. Idempotent and race-safe: the webhook and the safety
    job can land at the same moment, so the payment row is locked and only the
    first caller creates the order rows, sends the emails and starts the SIMs.
    `payment` is refreshed from the database before returning.
    """
    if payment.processed:
        return

    from apps.sim_orders.models import SimCartOrder

    with transaction.atomic():
        locked = CheckoutPayment.objects.select_for_update().get(pk=payment.pk)
        if locked.processed:
            payment.refresh_from_db()
            return

        data = locked.payload or {}
        cart = data.get("cart", [])

        def is_sim(item):
            st = str(item.get("simType") or item.get("metadata", {}).get("simType") or "").lower()
            return "esim" in st or "psim" in st

        sim_lines = [i for i in cart if is_sim(i)]
        other_lines = [i for i in cart if not is_sim(i)]

        if sim_lines:
            SimCartOrder.objects.create(
                email=locked.email,
                customer_name=f"{data.get('billingAddress', {}).get('firstName', '')} "
                               f"{data.get('billingAddress', {}).get('lastName', '')}".strip(),
                order_type="sim",
                # checkout_order_ref links this row back to its payment.
                raw_data={**data, "cart": sim_lines, "checkout_order_ref": locked.order_ref},
            )

        if other_lines:
            BqOrder.objects.create(raw_data={**data, "cart": other_lines})

        # Immutable line snapshots for returns/refunds (Returns Addendum Q1).
        # Own savepoint, never raises: it can't stop this order being processed.
        order_items.record_safely(locked)

        locked.processed = True
        update_fields = ["processed", "updated_at"]
        if sim_fulfilment.sim_plan_lines(data):
            # Activate the SIMs on the server — never rely on the browser.
            locked.sim_status = CheckoutPayment.SIM_PENDING
            update_fields.append("sim_status")
        locked.save(update_fields=update_fields)

        if locked.sim_status == CheckoutPayment.SIM_PENDING:
            sim_fulfilment.dispatch(locked.pk)  # runs after this transaction commits

    payment.refresh_from_db()

    # Count the coupon as used only once the order is paid (limit / once per customer).
    _record_coupon_usage(payment)

    # Send receipt email to customer
    _send_checkout_receipt(payment)

    # Tell the team (runs once: the 'processed' guard above stops repeats)
    _notify_team_of_checkout(payment)


_RETURNS_EVENT_TYPES = ("refund.created", "refund.updated", "refund.failed", "charge.refunded")


@csrf_exempt  # nosemgrep: no-csrf-exempt -- Stripe webhook, verified via signature, not CSRF token
def checkout_webhook(request):
    """POST /api/v1/checkout/webhook/

    Source of truth for 'paid' on the main checkout flow (CTO directive v1.3,
    U4/G1). Signature-verified; each event id is handled once. On
    payment_intent.succeeded for the order's OWN pinned payment, Stripe is
    asked again and the payment checked (`payment_verification.confirm_paid`)
    before the order is marked paid and its order rows created. If Stripe
    can't be asked, 503 makes Stripe retry later.
    """
    if request.method != "POST":
        return HttpResponse(status=405)

    secret = (
        getattr(settings, "STRIPE_CHECKOUT_WEBHOOK_SECRET", "")
        or getattr(settings, "STRIPE_WEBHOOK_SECRET", "")
        or ""
    )
    if not secret:
        logger.error("Checkout webhook rejected: no signing secret set (STRIPE_CHECKOUT_WEBHOOK_SECRET / STRIPE_WEBHOOK_SECRET)")
        return HttpResponse("Service unavailable", status=503)

    payload = request.body
    sig_header = request.META.get("HTTP_STRIPE_SIGNATURE", "")

    try:
        event = stripe.Webhook.construct_event(payload, sig_header, secret)
    except ValueError:
        return HttpResponse("Invalid payload", status=400)
    except stripe.error.SignatureVerificationError:
        return HttpResponse("Invalid signature", status=400)

    event = to_plain(event)  # stripe>=15 objects are not dicts: .get() would raise
    etype = event["type"]
    event_id = event.get("id") or ""

    # A replayed or duplicated delivery does nothing (U4/G1).
    if event_id and StripeWebhookEvent.objects.filter(event_id=event_id).exists():
        return JsonResponse({"received": True, "duplicate": True})

    ref = ""
    if etype in ("payment_intent.succeeded", "payment_intent.payment_failed", "payment_intent.canceled"):
        intent = event["data"]["object"]
        ref = (intent.get("metadata") or {}).get("order_ref") or ""
        payment = CheckoutPayment.objects.filter(order_ref=ref).first() if ref else None

        if payment is not None and payment.stripe_payment_intent_id != intent.get("id"):
            # A payment that isn't the one pinned to this order never touches it.
            logger.warning("Checkout webhook: payment for %s is not the order's pinned payment; ignored", ref)
            payment = None

        if payment is not None and etype == "payment_intent.succeeded":
            # The event is only a prompt: Stripe is asked again about the pinned
            # payment and every check applied (payment_verification).
            try:
                verdict = payment_verification.confirm_paid(payment.pk, source="webhook")
            except payment_verification.StripeUnavailable:
                logger.warning("Checkout webhook for %s: Stripe unavailable, asking Stripe to retry", ref)
                return HttpResponse("Payment check unavailable, retry later", status=503)
            if verdict.ok:
                # "Save this card" ticked at checkout: no-op for any other payment.
                payment_methods.save_from_payment_safely(intent)

        elif payment is not None and etype == "payment_intent.payment_failed":
            if payment.status == CheckoutPayment.STATUS_PENDING:
                payment.status = CheckoutPayment.STATUS_FAILED
                payment.save(update_fields=["status", "updated_at"])
            # Line slots are kept: a failed attempt is not final (the customer
            # can retry on the same payment with another card). They lapse on
            # expiry.

        elif (payment is not None and etype == "payment_intent.canceled"
              and payment.status != CheckoutPayment.STATUS_PAID):
            # The event is only a prompt (CTO V1.4 §04): Stripe is asked about
            # the pinned payment, and only a confirmed cancellation marks the
            # order failed and gives its line slots back (in one locked step).
            try:
                line_cap.on_payment_cancelled(payment)
            except payment_verification.StripeUnavailable:
                logger.warning("Checkout webhook for %s: Stripe unavailable, asking Stripe to retry", ref)
                return HttpResponse("Payment check unavailable, retry later", status=503)

    elif etype in _RETURNS_EVENT_TYPES and getattr(settings, "RETURNS_REFUND_RECORDING_ENABLED", False):
        # Refund events (Returns Addendum Q13): their own branch, never the
        # payment path above. Errors are isolated and make Stripe retry.
        from apps.returns import webhooks as returns_webhooks

        try:
            ref = returns_webhooks.handle(event)
        except payment_verification.StripeUnavailable:
            logger.warning("Checkout webhook %s: Stripe unavailable for refund check, asking Stripe to retry", etype)
            return HttpResponse("Refund check unavailable, retry later", status=503)
        except Exception:
            logger.exception("Checkout webhook %s (%s) failed in returns; Stripe will retry", etype, event_id)
            return HttpResponse("Refund event not processed, retry later", status=500)

    if event_id:
        StripeWebhookEvent.objects.get_or_create(
            event_id=event_id, defaults={"event_type": etype[:100], "order_ref": ref[:24]},
        )
    return JsonResponse({"received": True})
