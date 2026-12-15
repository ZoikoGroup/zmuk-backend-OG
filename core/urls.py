import os

from django.contrib import admin
from django.urls import path, include, re_path
from django.http import HttpResponse
from apps.sims.media import serve_public_media

def home(request):
    return HttpResponse("ZoikomobileUK Django API is running")

urlpatterns = [
    path('', home),
    path('admin/', admin.site.urls),
    path('ckeditor5/', include('django_ckeditor_5.urls')),
    path('api/blog/', include('apps.blog.api_urls', namespace='blog_api')),
    path('api/business-enterprise/', include('apps.business_enterprise.urls')),
    path('api/products/', include('apps.products.api_urls', namespace='products_api')),  # Keep this one
    path('api/plans/', include('apps.plans.api_urls')),
    path('api/accounts/', include('apps.accounts.urls')),
    path("api/recharge/", include("apps.recharge.urls")),
    path("api/v1/transatel/", include("apps.sims.transatel_urls")),
    path("api/student-discount/", include("apps.student_discount.urls")),
    # path("api/responder/", include("apps.first_responder.urls")),
    # path("api/military-discount/", include('apps.military_discount.urls')),
    # path("api/marine-discount/",include("apps.marine_discount.urls")),
    # path("api/senior-discount/", include("apps.senior_discount.urls")),
  
    path("api/",include("apps.travelpartners.urls")),
    path("api/",include("apps.activation.urls")),
    # Activate your SIM: status and set-up (CTO ZMUK-ACT-001). Off unless ACTIVATION_STATUS_ENABLED.
    path("api/v1/activation/", include("apps.activation.v1_urls")),
    path("api/", include("apps.contact.urls")),
    path("api/v1/", include("apps.coupons.api_urls")),
    path("api/", include("apps.switch.urls")),
    path("api/", include("apps.news.urls")),
    path('api/newsletter/', include('apps.newsletter.urls')),
    path('jobs/', include('apps.jobs.urls')),
    path('careers/', include('apps.careers.urls')),
    path('search/', include('apps.search.urls')),
    path('api/travel-ecosystem-partner/', include('apps.travel_ecosystem_partner.urls')),
    path("api/v1/sim_orders/", include("apps.sim_orders.urls")),
    path("api/v1/", include("apps.orders.urls")),
    path("api/v1/sims/", include("apps.sims.urls")),  # sim-orders/ (reserve+activate via Transatel), sims/availability/, sims/reserve/, sims/release/
    path("api/v1/lines/", include("apps.add_line.urls")),  # Add a New Number: lines, eligibility, checkout, porting
    path("api/v1/", include("apps.roaming.urls")),  # Roaming & Travel: destinations, lines/<id>/roaming-quote/
    path("api/v1/", include("apps.plan_change.urls")),  # Change or upgrade plan: lines/<id>/change-plan/…, change-plan/<ref>/
    path("api/v1/", include("apps.offers.urls")),  # Latest offers: limited-time offer cards (offers/)
    path("api/v1/", include("apps.sim_change.urls")),  # Change SIM type (CT-005): lines/<id>/sim-type-options|changes, sim-type-changes/<id>/
    path("api/v1/payment-methods/", include("apps.payment_methods.urls")),
    path("api/v1/", include("apps.returns.urls")),  # Returns, refunds & repairs: returns/staff/… (staff only, B10)  # Saved cards: list, add (SetupIntent), default, remove, webhook
    path("api/", include("apps.enterprise.urls")),
    path("api/", include("apps.public_sector.urls")),
    path('api/', include('apps.integrations.urls')),
    path("api/security/", include("apps.security.urls")),
    path("api/support/", include("apps.support.urls")),
    


    # # path("api/products/", include("apps.products.urls")),  # Duplicate - commented out  # ← Remove/comment this duplicate line
    # path('api/v1/', include('apps.coupons.urls')),
    # path('api/form/', include('apps.forms_api.urls')),
    # path('api/form/', include('apps.demo_api.urls')),
]


USE_S3 = os.getenv("USE_S3", "False") == "True"

if not USE_S3:
    # eSIM QR images (media/esim_qr/…) are never served publicly
    # (CTO Directive 28 Nov 2026, R1 / U3); the rest of MEDIA_ROOT is.
    urlpatterns += [
        re_path(r"^media/(?P<path>.*)$", serve_public_media),
    ]