"""Public media serving without eSIM QR images (CTO Directive 28 Nov 2026, R1 / U3).

QR images were saved as `media/esim_qr/YYYY/MM/<ICCID>.png` and served to
anyone at a guessable URL. This replacement for Django's `serve` refuses every
path under `esim_qr/` (whatever the case or `../` tricks) and serves the rest
of MEDIA_ROOT as before. Privileged staff see QR images only through the
authenticated admin view (`SimAdmin.esim_qr_view`).

S3 / CDN delivery is outside Django: Operations must block public access to
the `esim_qr/` prefix and clear cached copies (see the R1 handover note).
"""

import posixpath
from urllib.parse import unquote

from django.conf import settings
from django.http import Http404
from django.views.static import serve

from .credentials import QR_MEDIA_PREFIX


def is_protected_media(path: str) -> bool:
    normalized = posixpath.normpath(unquote(str(path or "")).replace("\\", "/")).lstrip("/").lower()
    prefix = QR_MEDIA_PREFIX.rstrip("/")
    return normalized == prefix or normalized.startswith(prefix + "/")


def serve_public_media(request, path):
    if is_protected_media(path):
        raise Http404("Not found")
    return serve(request, path, document_root=settings.MEDIA_ROOT)
