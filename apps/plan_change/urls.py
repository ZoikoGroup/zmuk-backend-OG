"""Routes mounted under /api/v1/ in core/urls.py (Change or upgrade plan)."""

from django.urls import path

from . import views

app_name = "plan_change"

urlpatterns = [
    path("lines/<uuid:line_id>/change-plan/eligible/", views.EligibleView.as_view(), name="eligible"),
    path("lines/<uuid:line_id>/change-plan/quote/", views.QuoteView.as_view(), name="quote"),
    path("lines/<uuid:line_id>/change-plan/quote/<str:quote_id>/documents/<str:doc_type>/",
         views.DocumentView.as_view(), name="document"),
    path("lines/<uuid:line_id>/change-plan/", views.CreateView.as_view(), name="create"),
    path("change-plan/", views.ListView.as_view(), name="list"),
    path("change-plan/<str:reference>/", views.DetailView.as_view(), name="detail"),
    path("change-plan/<str:reference>/cancel/", views.CancelView.as_view(), name="cancel"),
]
