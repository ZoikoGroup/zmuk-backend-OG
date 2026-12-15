"""Routes mounted under /api/v1/ in core/urls.py (Returns, Refunds & Repairs).

returns/staff/…   staff (token + is_staff + a per-action permission)
returns/guest/…   guest link + order-scoped cookie session (RETURNS_SELF_SERVICE_ENABLED)
returns/account/… signed-in My Zoiko (RETURNS_MYZOIKO_ENABLED)
"""

from django.urls import path

from . import customer_api as c
from . import staff_api as v

app_name = "returns"

S = "returns/staff/"
G = "returns/guest/"
A = "returns/account/"

urlpatterns = [
    # Guest (B12)
    path(f"{G}link/", c.GuestLinkView.as_view(), name="guest-link"),
    path(f"{G}session/", c.GuestSessionView.as_view(), name="guest-session"),
    path(f"{G}order/", c.GuestOrderView.as_view(), name="guest-order"),
    path(f"{G}returns/", c.GuestReturnsView.as_view(), name="guest-returns"),
    path(f"{G}returns/<str:reference>/", c.GuestReturnDetailView.as_view(), name="guest-return"),
    path(f"{G}returns/<str:reference>/withdraw/", c.GuestReturnDetailView.as_view(action="withdraw"),
         name="guest-return-withdraw"),
    path(f"{G}returns/<str:reference>/review/", c.GuestReturnDetailView.as_view(action="review"),
         name="guest-return-review"),
    # My Zoiko (B12)
    path(f"{A}orders/", c.AccountOrdersView.as_view(), name="account-orders"),
    path(f"{A}orders/<str:order_ref>/", c.AccountOrderView.as_view(), name="account-order"),
    path(f"{A}orders/<str:order_ref>/returns/", c.AccountOrderReturnsView.as_view(), name="account-order-returns"),
    path(f"{A}returns/", c.AccountReturnsView.as_view(), name="account-returns"),
    path(f"{A}returns/<str:reference>/", c.AccountReturnDetailView.as_view(), name="account-return"),
    path(f"{A}returns/<str:reference>/withdraw/", c.AccountReturnDetailView.as_view(action="withdraw"),
         name="account-return-withdraw"),
    path(f"{A}returns/<str:reference>/review/", c.AccountReturnDetailView.as_view(action="review"),
         name="account-return-review"),

    # Return cases (queue, detail, lifecycle, entitlement, logistics)
    path(f"{S}cases/", v.CaseListView.as_view(), name="staff-cases"),
    path(f"{S}cases/<str:reference>/", v.CaseDetailView.as_view(), name="staff-case"),
    path(f"{S}cases/<str:reference>/transition/", v.CaseTransitionView.as_view(), name="staff-case-transition"),
    path(f"{S}cases/<str:reference>/entitlement/", v.CaseEntitlementView.as_view(), name="staff-case-entitlement"),
    path(f"{S}cases/<str:reference>/logistics/", v.CaseLogisticsView.as_view(), name="staff-case-logistics"),
    path(f"{S}cases/<str:reference>/review/", v.CaseReviewView.as_view(), name="staff-case-review"),
    path(f"{S}cases/<str:reference>/withdraw/", v.CaseWithdrawView.as_view(), name="staff-case-withdraw"),
    # Refunds (Finance maker / checker / recording)
    path(f"{S}cases/<str:reference>/refund-allocations/", v.CaseAllocationsView.as_view(),
         name="staff-case-allocations"),
    path(f"{S}cases/<str:reference>/stripe-refunds/", v.CaseStripeRefundView.as_view(),
         name="staff-case-stripe-refund"),
    path(f"{S}refund-allocations/<int:pk>/approve/", v.AllocationApproveView.as_view(),
         name="staff-allocation-approve"),
    path(f"{S}refund-allocations/<int:pk>/cancel/", v.AllocationCancelView.as_view(),
         name="staff-allocation-cancel"),
    # Temporary manual refund register (while refund recording is off)
    path(f"{S}cases/<str:reference>/manual-refunds/", v.CaseManualRefundView.as_view(),
         name="staff-case-manual-refund"),
    path(f"{S}manual-refunds/", v.ManualRefundListView.as_view(), name="staff-manual-refunds"),
    path(f"{S}manual-refunds/<str:reference>/", v.ManualRefundDetailView.as_view(), name="staff-manual-refund"),
    *[path(f"{S}manual-refunds/<str:reference>/{a}/", v.ManualRefundActionView.as_view(action=a),
           name=f"staff-manual-refund-{a}") for a in ("check", "query", "resubmit", "void", "refresh")],
    # Notices received by email / phone / post
    path(f"{S}intakes/", v.IntakeListView.as_view(), name="staff-intakes"),
    path(f"{S}intakes/<str:reference>/", v.IntakeDetailView.as_view(), name="staff-intake"),
    path(f"{S}intakes/<str:reference>/assisted-verification/", v.IntakeProposeView.as_view(),
         name="staff-intake-propose"),
    path(f"{S}intakes/<str:reference>/assisted-verification/decision/", v.IntakeDecideView.as_view(),
         name="staff-intake-decide"),
    path(f"{S}intakes/<str:reference>/unverifiable/", v.IntakeUnverifiableView.as_view(),
         name="staff-intake-unverifiable"),
    # Orders, shipments, delivery evidence
    path(f"{S}orders/<str:order_ref>/", v.OrderView.as_view(), name="staff-order"),
    path(f"{S}orders/<str:order_ref>/shipments/", v.OrderShipmentsView.as_view(), name="staff-order-shipments"),
    path(f"{S}shipments/<int:pk>/evidence/", v.ShipmentEvidenceView.as_view(), name="staff-shipment-evidence"),
    path(f"{S}evidence/pending-review/", v.EvidencePendingView.as_view(), name="staff-evidence-pending"),
    path(f"{S}evidence/<int:pk>/second-review/", v.EvidenceSecondReviewView.as_view(),
         name="staff-evidence-second-review"),
    # Order item snapshot review (Finance)
    path(f"{S}order-items/<int:pk>/review/", v.OrderItemReviewView.as_view(), name="staff-order-item-review"),
    # Stock
    path(f"{S}stock/", v.StockListView.as_view(), name="staff-stock"),
    path(f"{S}stock/<int:variant_id>/opening/", v.StockOpeningView.as_view(), name="staff-stock-opening"),
    path(f"{S}stock/<int:variant_id>/verify-opening/", v.StockVerifyOpeningView.as_view(),
         name="staff-stock-verify-opening"),
    path(f"{S}stock/<int:variant_id>/quarantine/", v.StockQuarantineView.as_view(), name="staff-stock-quarantine"),
]
