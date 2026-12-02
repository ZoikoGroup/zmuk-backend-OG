"""Customer acceptance of a quote → a `CH-` plan change (Screen 4).

One transaction: re-validate the signed quote (owner, line, expiry, single
use, fresh re-price), check consent and the server-recorded document opens,
take the line's lock (real changes only), store the immutable consent, then
schedule the change. Duplicate submits are handled by the Idempotency-Key in
the view.
"""

from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.sim_change.services import line_lock

from ..models import PlanChangeConsent, PlanChangeQuote, PlanChangeRequest
from . import content
from . import quote as quotes
from .gate import DRY_RUN, PlanChangeError
from .transitions import LOCK_OP, S, record_event, transition


def _documents_given(quote, mode, opened: list) -> list[dict]:
    if mode == DRY_RUN:
        return [{"type": t, "version": "DRY-RUN", "opened_at": None} for t in content.REQUIRED_DOCUMENTS]
    given = []
    for doc_type in content.REQUIRED_DOCUMENTS:
        record = quote.document_opens.filter(document_type=doc_type).order_by("opened_at").first()
        if record is None or doc_type not in (opened or []):
            raise PlanChangeError("DOCUMENTS_NOT_OPENED", "Please open both contract documents before you agree.", 422)
        given.append({"type": doc_type, "version": record.document_version, "opened_at": record.opened_at.isoformat()})
    return given


def submit(owner, line, mode: str, data: dict, *, ip=None, user_agent="") -> PlanChangeRequest:
    with transaction.atomic():
        quote = (PlanChangeQuote.objects.select_for_update()
                 .filter(reference=str(data.get("quote_id") or ""), owner=owner, line=line).first())
        if quote is None:
            raise PlanChangeError("QUOTE_INVALID", "This quote isn't valid for this number. Please get a new quote.")
        quotes.check_still_valid(quote, data.get("quote_token"), mode)
        if not quote.self_service_allowed:
            raise PlanChangeError(quote.block_code, quotes.BLOCK_MESSAGES[quote.block_code])

        consent = content.consent(mode)
        if consent is None:
            raise PlanChangeError("CONSENT_UNAVAILABLE", quotes.BLOCK_MESSAGES["CONSENT_UNAVAILABLE"])
        if data.get("consent_version") != consent[0]:
            raise PlanChangeError("CONSENT_VERSION_MISMATCH",
                                  "The agreement wording has changed. Please review the change again.", 422)
        documents = _documents_given(quote, mode, data.get("documents_opened"))

        request = PlanChangeRequest(
            owner=owner, line=line, quote=quote, status=S.CUSTOMER_ACCEPTED,
            effective_date=quote.effective_date, cancel_cutoff_at=quotes.cutoff_for(quote.effective_date),
            dry_run=quote.dry_run,
        )
        if not request.dry_run:  # a dry run never holds a real customer's line
            try:
                line_lock.acquire(line, LOCK_OP, request.reference)
            except line_lock.LineBusy as exc:
                raise PlanChangeError(exc.code, exc.message) from exc
        try:
            with transaction.atomic():
                request.save()
        except IntegrityError:
            raise PlanChangeError("CHANGE_SCHEDULED", "A plan change is already scheduled for this number.")

        PlanChangeConsent.objects.create(
            request=request, consent_version=consent[0], consent_statement=consent[1],
            quote_hash=quote.quote_hash, documents=documents, accepted_at=timezone.now(),
            ip_address=ip, user_agent=(user_agent or "")[:255],
        )
        quote.used_at = timezone.now()
        quote.save(update_fields=["used_at"])
        record_event(request, "request_created", actor=owner, role="customer", after=S.CUSTOMER_ACCEPTED,
                     quote=quote.reference, consent_version=consent[0])
        return transition(request, S.SCHEDULED, actor=owner, role="customer")


def open_document(quote: PlanChangeQuote, doc_type: str):
    """Serve a contract document and record that it was opened.

    No approved plan-change contract pack exists yet (Part B), so this always
    refuses. When it exists: render it, store a PlanChangeDocumentOpen for
    `quote`, and return the file.
    """
    if doc_type not in content.REQUIRED_DOCUMENTS:
        raise PlanChangeError("DOCUMENT_NOT_FOUND", "That document doesn't exist.", 404)
    raise PlanChangeError("DOCUMENTS_UNAVAILABLE", quotes.BLOCK_MESSAGES["DOCUMENTS_UNAVAILABLE"], 503)
