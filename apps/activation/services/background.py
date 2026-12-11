"""Run customer emails off the request (ACTIVATION_EMAIL_MODE).

"thread" (production): after the transaction commits, in a background thread,
so a reply never waits for an email; for guest/start this also means the
response time can't reveal whether a code was sent (A04).
"inline" (tests): straight away, in the caller.
Never raises: a failed email is logged, never shown to the customer.
"""

import logging
import threading

from django.conf import settings
from django.db import connection, transaction

logger = logging.getLogger("apps.activation")


def _safe(func, *args):
    try:
        func(*args)
    except Exception as exc:
        logger.error("Activation background task %s failed: %s", getattr(func, "__name__", func),
                     type(exc).__name__)


def run(func, *args) -> None:
    if getattr(settings, "ACTIVATION_EMAIL_MODE", "thread") == "inline":
        _safe(func, *args)
        return

    def target():
        try:
            _safe(func, *args)
        finally:
            connection.close()

    transaction.on_commit(lambda: threading.Thread(target=target, daemon=True).start())
