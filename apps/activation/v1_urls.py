"""/api/v1/activation/ — Activate your SIM status and set-up (CTO ZMUK-ACT-001)."""

from django.urls import path

from . import v1_views as views

urlpatterns = [
    path("guest/start/", views.GuestStartView.as_view(), name="activation-guest-start"),
    path("guest/verify/", views.GuestVerifyView.as_view(), name="activation-guest-verify"),
    path("guest/end/", views.GuestEndView.as_view(), name="activation-guest-end"),
    path("sim-match/", views.SimMatchView.as_view(), name="activation-sim-match"),
    path("status/", views.StatusView.as_view(), name="activation-status"),
    path("assistance/", views.AssistanceView.as_view(), name="activation-assistance"),
]
