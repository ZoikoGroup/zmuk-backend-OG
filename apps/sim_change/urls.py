"""Routes mounted under /api/v1/ in core/urls.py (Change SIM type, CT-005)."""

from django.urls import path

from . import views

app_name = "sim_change"

urlpatterns = [
    path("lines/<uuid:line_id>/sim-type-options/", views.SimTypeOptionsView.as_view(), name="options"),
    path("lines/<uuid:line_id>/sim-type-changes/quote/", views.SimTypeQuoteView.as_view(), name="quote"),
    path("lines/<uuid:line_id>/sim-type-changes/", views.SimTypeChangeCreateView.as_view(), name="create"),
    path("sim-type-changes/", views.SimTypeChangeListView.as_view(), name="list"),
    path("sim-type-changes/report-unauthorised-link/", views.ReportFromLinkView.as_view(), name="report-link"),
    path("sim-type-changes/<uuid:case_id>/", views.SimTypeChangeDetailView.as_view(), name="detail"),
    path("sim-type-changes/<uuid:case_id>/confirm/", views.SimTypeChangeConfirmView.as_view(), name="confirm"),
    path("sim-type-changes/<uuid:case_id>/cancel/", views.SimTypeChangeCancelView.as_view(), name="cancel"),
    path("sim-type-changes/<uuid:case_id>/confirm-receipt/", views.SimTypeChangeReceiptView.as_view(),
         name="confirm-receipt"),
    path("sim-type-changes/<uuid:case_id>/report-unauthorised/", views.SimTypeChangeReportView.as_view(),
         name="report-unauthorised"),
    path("sim-type-changes/<uuid:case_id>/activation-access/", views.SimTypeChangeEsimAccessView.as_view(),
         name="activation-access"),
    path("sim-type-changes/<uuid:case_id>/installed/", views.SimTypeChangeInstalledView.as_view(), name="installed"),

    # CT-004: lost / stolen report and Replace this SIM.
    path("lines/<uuid:line_id>/security-incident/", views.SecurityIncidentView.as_view(), name="security-incident"),
    path("lines/<uuid:line_id>/sim-replacement-options/", views.SimReplacementOptionsView.as_view(),
         name="replacement-options"),
    path("lines/<uuid:line_id>/sim-replacements/quote/", views.SimReplacementQuoteView.as_view(),
         name="replacement-quote"),
    path("lines/<uuid:line_id>/sim-replacements/", views.SimReplacementCreateView.as_view(),
         name="replacement-create"),
    path("sim-replacements/", views.SimReplacementListView.as_view(), name="replacement-list"),
    path("sim-replacements/<uuid:case_id>/", views.SimReplacementDetailView.as_view(), name="replacement-detail"),
    path("sim-replacements/<uuid:case_id>/confirm/", views.SimReplacementConfirmView.as_view(),
         name="replacement-confirm"),
    path("sim-replacements/<uuid:case_id>/cancel/", views.SimReplacementCancelView.as_view(),
         name="replacement-cancel"),
    path("sim-replacements/<uuid:case_id>/confirm-receipt/", views.SimReplacementReceiptView.as_view(),
         name="replacement-confirm-receipt"),
    path("sim-replacements/<uuid:case_id>/report-unauthorised/", views.SimReplacementReportView.as_view(),
         name="replacement-report-unauthorised"),
    path("sim-replacements/<uuid:case_id>/activation-access/", views.SimReplacementEsimAccessView.as_view(),
         name="replacement-activation-access"),
    path("sim-replacements/<uuid:case_id>/installed/", views.SimReplacementInstalledView.as_view(),
         name="replacement-installed"),
]
