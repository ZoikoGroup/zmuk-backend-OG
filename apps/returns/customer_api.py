"""Customer API for returns (Returns CTO v1.0 + Addendum v1.1 §05, B12). Mounted at /api/v1/returns/.

Guest (RETURNS_SELF_SERVICE_ENABLED, default OFF):
    POST   guest/link/                     {order_ref, email} → always the same 202 reply
    POST   guest/session/                  {token} → order-scoped session cookie
    DELETE guest/session/                  sign out
    GET    guest/order/                    this order's returnable items (masked)
    GET    guest/returns/                  this order's return cases
    POST   guest/returns/                  open a return (Idempotency-Key header)
    GET    guest/returns/<RET-ref>/
    POST   guest/returns/<RET-ref>/withdraw/ | review/
My Zoiko (RETURNS_MYZOIKO_ENABLED, default OFF; DRF Token):
    GET    account/orders/                 the account's own paid orders (trusted ownership only)
    GET    account/orders/<CHK-ref>/
    POST   account/orders/<CHK-ref>/returns/
    GET    account/returns/                GET account/returns/<RET-ref>/
    POST   account/returns/<RET-ref>/withdraw/ | review/

Never: a lookup by a bare RET/CHK reference, an order matched by email, a
reference made by the browser, or a "refunded" state Stripe hasn't confirmed.
Cookie-carrying guest writes also need `X-Requested-With: XMLHttpRequest` and
(if sent) an allowed Origin — a cross-site form can't send either.
"""

from __future__ import annotations

from django.conf import settings
from rest_framework import status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import SimpleRateThrottle
from rest_framework.views import APIView

from apps.orders.models import CheckoutPayment, OrderItem

from .models import ReturnCase
from .services import cases
from .services import guest_access as guest

S, F = ReturnCase.Status, ReturnCase.Financial

CUSTOMER_STATUS = {
    S.REQUESTED: "We've received your request",
    S.REVIEW: "We're reviewing your request",
    S.RETURN_IN_TRANSIT: "Your return is on its way to us",
    S.RECEIVED: "We've received your item",
    S.ASSESSED: "We've checked your item",
    S.REFUND: "Your refund is being arranged",
    S.REPAIR: "Your repair is in progress",
    S.REPLACEMENT: "Your replacement is in progress",
    S.CLOSED: "Completed",
    S.CLOSED_NOT_UPHELD: "Not upheld — you can ask us to review this decision",
}
CUSTOMER_REFUND = {
    F.NONE: "", F.APPROVED: "Refund approved", F.PENDING: "Refund being processed",
    F.PARTIALLY_REFUNDED: "Part of your refund has been paid", F.SUCCEEDED: "Refunded",
    F.FAILED: "There was a problem with your refund — we'll be in touch",
}
TIMELINE_KINDS = {"created", "status", "logistics", "financial", "review_requested"}


# ── throttles ────────────────────────────────────────────────────────────


class _IPThrottle(SimpleRateThrottle):
    def get_cache_key(self, request, view):
        return self.cache_format % {"scope": self.scope, "ident": self.get_ident(request)}


class LinkRequestThrottle(_IPThrottle):
    scope = "returns_link_request"


class LinkRedeemThrottle(_IPThrottle):
    scope = "returns_link_redeem"


class GuestThrottle(SimpleRateThrottle):
    scope = "returns_guest"

    def get_cache_key(self, request, view):
        ident = guest.throttle_key(request) or self.get_ident(request)
        return self.cache_format % {"scope": self.scope, "ident": ident}


class AccountThrottle(SimpleRateThrottle):
    scope = "returns_account"

    def get_cache_key(self, request, view):
        user = getattr(request, "user", None)
        ident = f"user:{user.pk}" if user is not None and user.is_authenticated else self.get_ident(request)
        return self.cache_format % {"scope": self.scope, "ident": ident}


# ── helpers ──────────────────────────────────────────────────────────────


def _error(code, message, http=status.HTTP_400_BAD_REQUEST, **extra):
    return Response({"code": code, "message": message, **extra}, status=http)


NOT_AVAILABLE = ("NOT_AVAILABLE", "Online returns aren't available yet. Please contact us and we'll help.")
NO_SESSION = ("SESSION_REQUIRED", "Your secure session has ended. Request a new link to continue.")


def _allowed_origins() -> set[str]:
    origins = getattr(settings, "CORS_ALLOWED_ORIGINS", []) or []
    if isinstance(origins, str):
        origins = origins.split(",")
    allowed = {o.strip().rstrip("/") for o in origins if o and o.strip()}
    frontend = (getattr(settings, "FRONTEND_URL", "") or "").strip().rstrip("/")
    if frontend:
        allowed.add(frontend)
    return allowed


def _cross_site_safe(request) -> bool:
    """Cookie-authenticated writes: custom header (forces a CORS preflight) + allowed Origin."""
    if request.headers.get("X-Requested-With", "") != "XMLHttpRequest":
        return False
    origin = (request.headers.get("Origin") or "").rstrip("/")
    return not origin or origin in _allowed_origins()


def _items_input(data, payment):
    rows = data.get("items")
    if not isinstance(rows, list) or not rows:
        raise cases.CaseRefused("NO_ITEMS", "Choose at least one item to return.")
    items = []
    for row in rows:
        try:
            pk, qty = int(row.get("order_item_id")), int(row.get("quantity", 1))
        except (AttributeError, TypeError, ValueError):
            raise cases.CaseRefused("BAD_INPUT", "Each item needs an order_item_id and a quantity.")
        oi = OrderItem.objects.filter(pk=pk, payment=payment).first()
        if oi is None:
            raise cases.CaseRefused("WRONG_ORDER", "An item does not belong to this order.")
        items.append((oi, qty))
    return items


def order_view(payment: CheckoutPayment) -> dict:
    """What a customer may see about their order: no payment, address or amounts."""
    devices = OrderItem.objects.filter(payment=payment, kind=OrderItem.Kind.PRODUCT).order_by("line_no")
    return {
        "order_ref": payment.order_ref,
        "ordered_on": (payment.payment_verified_at or payment.created_at).date().isoformat(),
        "email": guest.mask_email(payment.email),
        "items": [{
            "id": oi.pk, "name": oi.name, "quantity": oi.quantity,
            "returnable_quantity": max(oi.quantity - cases.claimed_quantity(oi.pk), 0),
        } for oi in devices],
        "items_pending": not OrderItem.objects.filter(payment=payment).exists(),
    }


def case_view(case: ReturnCase) -> dict:
    """Customer-safe view: no staff names, internal notes or unconfirmed refunds."""
    decided = case.entitlement in (ReturnCase.Entitlement.UPHELD, ReturnCase.Entitlement.PARTIALLY_UPHELD,
                                   ReturnCase.Entitlement.NOT_UPHELD)
    return {
        "reference": case.reference,
        "order_ref": case.payment.order_ref,
        "status": case.status,
        "status_label": CUSTOMER_STATUS.get(case.status, ""),
        "reason": case.reason,
        "requested_remedy": case.requested_remedy,
        "refund_status": case.financial_status,
        "refund_label": CUSTOMER_REFUND.get(case.financial_status, ""),
        "return_parcel": case.logistics_status,
        "decision": case.entitlement if decided else None,
        "decision_explanation": case.entitlement_explanation if decided else "",
        "can_withdraw": case.status in (S.REQUESTED, S.REVIEW) and case.entitlement == ReturnCase.Entitlement.PENDING,
        "can_request_review": case.status == S.CLOSED_NOT_UPHELD,
        "notice_received_at": case.notice_received_at.isoformat(),
        "created_at": case.created_at.isoformat(),
        "items": [{"name": ri.order_item.name, "quantity": ri.quantity}
                  for ri in case.items.select_related("order_item")],
        "timeline": [{"at": e.created_at.isoformat(), "kind": e.kind, "to": e.to_status}
                     for e in case.events.filter(kind__in=TIMELINE_KINDS)],
    }


def _create(request, payment, *, channel, customer=None):
    data = request.data
    description = str(data.get("description") or "")[:2000]
    case = cases.create_case(
        payment, items=_items_input(data, payment), reason=str(data.get("reason") or ""), channel=channel,
        customer=customer, idempotency_key=request.headers.get("Idempotency-Key", "") or "",
        description=description,
        requested_remedy=str(data.get("requested_remedy") or ReturnCase.Remedy.UNDECIDED),
    )
    return Response(case_view(case), status=status.HTTP_201_CREATED)


def _case_action(case, action, request):
    reason = str(request.data.get("reason") or "")[:1000]
    if action == "withdraw":
        case = cases.withdraw(case, actor=None, reason=reason or "Withdrawn by the customer")
    else:
        if not reason.strip():
            return _error("REASON_REQUIRED", "Tell us why you'd like the decision reviewed.")
        case = cases.request_review(case, actor=None, reason=reason)
    return Response(case_view(ReturnCase.objects.select_related("payment").get(pk=case.pk)))


class _CustomerView(APIView):
    def handle_exception(self, exc):
        if isinstance(exc, cases.CaseRefused):
            code = exc.code
            http = status.HTTP_400_BAD_REQUEST if code in {"BAD_INPUT", "NO_ITEMS", "BAD_QUANTITY",
                                                         "WRONG_ORDER"} else status.HTTP_409_CONFLICT
            extra = {k: v for k, v in (exc.extra or {}).items() if k in ("bought", "already")}
            return _error(code, exc.message, http, **extra)
        if isinstance(exc, guest.AccessRefused):
            return _error(exc.code, exc.message, exc.status)
        return super().handle_exception(exc)


# ── guest ────────────────────────────────────────────────────────────────


class _GuestView(_CustomerView):
    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [GuestThrottle]
    needs_session = True

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        self.session = None

    def dispatch_guard(self, request):
        if not guest.enabled():
            return _error(*NOT_AVAILABLE, http=status.HTTP_404_NOT_FOUND)
        if request.method not in ("GET", "HEAD", "OPTIONS") and not _cross_site_safe(request):
            return _error("FORBIDDEN", "This request can't be accepted.", status.HTTP_403_FORBIDDEN)
        if self.needs_session:
            self.session = guest.resolve(request)
            if self.session is None:
                return _error(*NO_SESSION, http=status.HTTP_401_UNAUTHORIZED)
        return None

    def guarded(self, request, handler, *args):
        if (denied := self.dispatch_guard(request)) is not None:
            return denied
        return handler(request, *args)


class GuestLinkView(_GuestView):
    throttle_classes = [LinkRequestThrottle]
    needs_session = False

    def post(self, request):
        return self.guarded(request, self._post)

    def _post(self, request):
        guest.request_link(request.data.get("order_ref"), request.data.get("email"),
                           ip=request.META.get("REMOTE_ADDR") or None)
        return Response({"message": guest.LINK_SENT_MESSAGE.format(minutes=guest.link_minutes())},
                        status=status.HTTP_202_ACCEPTED)


class GuestSessionView(_GuestView):
    throttle_classes = [LinkRedeemThrottle]
    needs_session = False

    def post(self, request):
        return self.guarded(request, self._post)

    def _post(self, request):
        session, secret = guest.redeem(str(request.data.get("token") or ""), request)
        response = Response({"order": order_view(session.payment),
                             "session_expires_at": session.expires_at.isoformat(),
                             "idle_minutes": guest.idle_minutes()}, status=status.HTTP_201_CREATED)
        guest.set_cookie(response, secret)
        return response

    def delete(self, request):
        return self.guarded(request, self._delete)

    def _delete(self, request):
        session = guest.resolve(request)
        if session is not None:
            guest.end(session)
        response = Response(status=status.HTTP_204_NO_CONTENT)
        guest.clear_cookie(response)
        return response


class GuestOrderView(_GuestView):
    def get(self, request):
        return self.guarded(request, lambda r: Response(order_view(self.session.payment)))


class GuestReturnsView(_GuestView):
    def get(self, request):
        return self.guarded(request, self._get)

    def _get(self, request):
        qs = ReturnCase.objects.select_related("payment").filter(payment=self.session.payment)
        return Response({"results": [case_view(c) for c in qs]})

    def post(self, request):
        return self.guarded(request, lambda r: _create(r, self.session.payment,
                                                        channel=ReturnCase.Channel.PORTAL_GUEST))


class GuestReturnDetailView(_GuestView):
    action = None

    def _case(self, reference):
        return ReturnCase.objects.select_related("payment").filter(
            reference=reference, payment=self.session.payment).first()

    def get(self, request, reference):
        return self.guarded(request, self._get, reference)

    def _get(self, request, reference):
        case = self._case(reference)
        return _error("NOT_FOUND", "Return not found.", status.HTTP_404_NOT_FOUND) if case is None \
            else Response(case_view(case))

    def post(self, request, reference):
        return self.guarded(request, self._post, reference)

    def _post(self, request, reference):
        case = self._case(reference)
        if case is None or self.action is None:
            return _error("NOT_FOUND", "Return not found.", status.HTTP_404_NOT_FOUND)
        return _case_action(case, self.action, request)


# ── My Zoiko (signed in) ─────────────────────────────────────────────────


class _AccountView(_CustomerView):
    permission_classes = [IsAuthenticated]
    throttle_classes = [AccountThrottle]

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if not getattr(settings, "RETURNS_MYZOIKO_ENABLED", False):
            raise cases.CaseRefused("NOT_AVAILABLE", NOT_AVAILABLE[1])

    def handle_exception(self, exc):
        if isinstance(exc, cases.CaseRefused) and exc.code == "NOT_AVAILABLE":
            return _error(exc.code, exc.message, status.HTTP_404_NOT_FOUND)
        return super().handle_exception(exc)

    def own_order(self, request, order_ref):
        # Trusted ownership only: the order was placed signed in to this account.
        return CheckoutPayment.objects.filter(order_ref=order_ref, user=request.user,
                                              status=CheckoutPayment.STATUS_PAID).first()

    def own_case(self, request, reference):
        return ReturnCase.objects.select_related("payment").filter(
            reference=reference, payment__user=request.user).first()


class AccountOrdersView(_AccountView):
    def get(self, request):
        qs = CheckoutPayment.objects.filter(user=request.user, status=CheckoutPayment.STATUS_PAID,
                                            items__kind=OrderItem.Kind.PRODUCT).distinct().order_by("-created_at")
        return Response({"results": [order_view(p) for p in qs[:50]]})


class AccountOrderView(_AccountView):
    def get(self, request, order_ref):
        payment = self.own_order(request, order_ref)
        return _error("NOT_FOUND", "Order not found.", status.HTTP_404_NOT_FOUND) if payment is None \
            else Response(order_view(payment))


class AccountOrderReturnsView(_AccountView):
    def post(self, request, order_ref):
        payment = self.own_order(request, order_ref)
        if payment is None:
            return _error("NOT_FOUND", "Order not found.", status.HTTP_404_NOT_FOUND)
        return _create(request, payment, channel=ReturnCase.Channel.PORTAL_ACCOUNT, customer=request.user)


class AccountReturnsView(_AccountView):
    def get(self, request):
        qs = ReturnCase.objects.select_related("payment").filter(payment__user=request.user)
        return Response({"results": [case_view(c) for c in qs[:100]]})


class AccountReturnDetailView(_AccountView):
    action = None

    def get(self, request, reference):
        case = self.own_case(request, reference)
        return _error("NOT_FOUND", "Return not found.", status.HTTP_404_NOT_FOUND) if case is None \
            else Response(case_view(case))

    def post(self, request, reference):
        case = self.own_case(request, reference)
        if case is None or self.action is None:
            return _error("NOT_FOUND", "Return not found.", status.HTTP_404_NOT_FOUND)
        return _case_action(case, self.action, request)
