"""Plan-change state machine (CTO v1.0 §06, Addendum V1.1 B3).

Main lifecycle:

    CUSTOMER_ACCEPTED → SCHEDULED → SUPPLIER_PENDING → BILLING_PENDING → EFFECTIVE
    side states: MANUAL_REVIEW, BLOCKED; terminal: EFFECTIVE, CANCELLED, FAILED

Network (supplier) and billing (Finance) are independent sub-states that may
confirm in either order. The main status is DERIVED from them by `settle`:

* before the effective date → SCHEDULED, even if both have confirmed;
* on/after it → SUPPLIER_PENDING until the network confirms, then
  BILLING_PENDING until Finance approves, then EFFECTIVE.

Supplier work starts at the cancellation cut-off (`start_supplier_work`):
the customer can cancel until then, never after. Real changes hold the
line's lock throughout and re-check it before supplier work and before the
line is changed. On EFFECTIVE a real change updates the line's plan/term and
writes a verified ledger version; a dry run changes nothing.
"""

import logging

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from apps.add_line.models import Line
from apps.add_line.services import audit
from apps.line_ledger import services as ledger
from apps.sim_change.models import LineOperationLock
from apps.sim_change.services import line_lock

from ..models import PlanChangeEvent, PlanChangeRequest, PlanChangeSupplierCommand
from .gate import BILLING_PERM, OPERATE_PERM, PlanChangeError, uk_today

logger = logging.getLogger("apps.plan_change")

R = PlanChangeRequest
S = R.Status
SUP = R.SupplierState
BILL = R.BillingState
LOCK_OP = LineOperationLock.Operation.PLAN_CHANGE

ALLOWED = {
    S.CUSTOMER_ACCEPTED: {S.SCHEDULED, S.MANUAL_REVIEW, S.BLOCKED, S.CANCELLED},
    # On the effective date `settle` moves straight to wherever the
    # confirmations already are (they may have arrived while scheduled).
    S.SCHEDULED: {S.SUPPLIER_PENDING, S.BILLING_PENDING, S.EFFECTIVE, S.MANUAL_REVIEW, S.BLOCKED, S.CANCELLED},
    S.SUPPLIER_PENDING: {S.BILLING_PENDING, S.EFFECTIVE, S.MANUAL_REVIEW, S.FAILED},
    S.BILLING_PENDING: {S.SUPPLIER_PENDING, S.EFFECTIVE, S.MANUAL_REVIEW, S.FAILED},
    S.MANUAL_REVIEW: {S.SCHEDULED, S.SUPPLIER_PENDING, S.BILLING_PENDING, S.CANCELLED, S.FAILED},
    S.BLOCKED: {S.MANUAL_REVIEW, S.CANCELLED, S.FAILED},
}


def _locked(request: PlanChangeRequest) -> PlanChangeRequest:
    return PlanChangeRequest.objects.select_for_update().select_related("quote", "line").get(pk=request.pk)


def record_event(request, kind, *, actor=None, role="", before="", after="", **detail):
    return PlanChangeEvent.objects.create(
        request=request, actor=actor, actor_role=role, kind=kind, status_before=before, status_after=after,
        detail=detail, dry_run=request.dry_run,
    )


def transition(request, to_status, *, actor=None, role="system", reason="", **detail):
    """Move `request` (already locked by the caller) to `to_status`."""
    before = request.status
    if before == to_status:
        return request
    if to_status not in ALLOWED.get(before, set()):
        raise PlanChangeError("TRANSITION_NOT_ALLOWED", f"A change can't move from {before} to {to_status}.")
    request.status = to_status
    request.version += 1
    if reason:
        request.status_reason = reason[:255]
    elif to_status in (S.SCHEDULED, S.SUPPLIER_PENDING, S.BILLING_PENDING, S.EFFECTIVE):
        request.status_reason = ""  # back in the normal flow
    request.save(update_fields=["status", "status_reason", "version", "updated_at"])
    record_event(request, "status_changed", actor=actor, role=role, before=before, after=to_status,
                 reason=reason, **detail)
    if to_status in R.TERMINAL:
        _release(request, to_status)
    return request


def _release(request, to_status):
    if not request.dry_run:
        line_lock.release(request.line, request.reference, reason=f"plan change {to_status.lower()}")
    PlanChangeSupplierCommand.objects.filter(
        request=request, status=PlanChangeSupplierCommand.Status.PENDING,
    ).update(status=PlanChangeSupplierCommand.Status.CANCELLED, updated_at=timezone.now())


def _require(user, perm, what):
    if user is None or not user.is_authenticated or not user.has_perm(perm):
        raise PlanChangeError("PERMISSION_DENIED", f"You don't have permission to {what}.", 403)


def _require_lock(request):
    if request.dry_run:
        return
    try:
        line_lock.verify_held(request.line, LOCK_OP, request.reference)
    except line_lock.LineBusy as exc:
        raise PlanChangeError(exc.code, exc.message) from exc


# ── Derived status ───────────────────────────────────────────────────────


def settle(request, *, actor=None, role="system"):
    """Derive the main status from the sub-states and the date (caller holds the lock)."""
    if request.is_terminal or request.status in (S.MANUAL_REVIEW, S.BLOCKED, S.CUSTOMER_ACCEPTED):
        return request
    if uk_today() < request.effective_date:
        return transition(request, S.SCHEDULED, actor=actor, role=role) if request.status != S.SCHEDULED else request
    if request.supplier_state != SUP.CONFIRMED:
        return transition(request, S.SUPPLIER_PENDING, actor=actor, role=role)
    if request.billing_state != BILL.APPROVED:
        return transition(request, S.BILLING_PENDING, actor=actor, role=role)
    return _make_effective(request, actor=actor, role=role)


def _make_effective(request, *, actor=None, role="system"):
    """Both confirmed and the authorised date has arrived (V1.1 B3)."""
    if not request.dry_run:
        _require_lock(request)
        line = Line.objects.select_for_update().get(pk=request.line_id)
        quote = request.quote
        if line.plan_id != quote.from_plan_id:
            return transition(request, S.MANUAL_REVIEW, actor=actor, role=role,
                              reason="The line's plan changed since the quote; check before applying.")
        before = (line.plan_id, line.term)
        line.plan_id, line.term = quote.to_plan_id, quote.to_term
        line.save(update_fields=["plan", "term", "updated_at"])
        body_to = quote.body.get("to", {})
        ledger.record_plan_change(
            line, reference=request.reference, approver=request.billing_approved_by, plan=quote.to_plan,
            term=quote.to_term, recurring_price=quote.proposed_amount, effective_from=request.effective_date,
            contract_start=_date(body_to.get("contract_start")), contract_end=_date(body_to.get("contract_end")),
            evidence=request.billing_evidence,
        )
        audit.record("plan_changed", line=line, actor=actor, before=f"{before[0]}/{before[1]}",
                     after=f"{line.plan_id}/{line.term}", reference=request.reference)
    request.commercial_effective_at = timezone.now()
    request.save(update_fields=["commercial_effective_at", "updated_at"])
    return transition(request, S.EFFECTIVE, actor=actor, role=role)


def _date(value):
    from datetime import date

    return date.fromisoformat(value) if value else None


# ── Scheduler ────────────────────────────────────────────────────────────


def start_supplier_work(request):
    """At the cut-off: cancellation closes, network and billing work begins."""
    with transaction.atomic():
        request = _locked(request)
        if request.status != S.SCHEDULED or request.supplier_state != SUP.NOT_STARTED:
            return request
        if request.cancel_cutoff_at > timezone.now():
            return request
        try:
            _require_lock(request)
        except PlanChangeError as exc:
            return transition(request, S.MANUAL_REVIEW, reason=f"Line lock problem before supplier work: {exc.message}")
        request.supplier_state = SUP.WAITING
        request.billing_state = BILL.WAITING
        request.save(update_fields=["supplier_state", "billing_state", "updated_at"])
        if not request.dry_run:
            PlanChangeSupplierCommand.objects.get_or_create(
                request=request, idempotency_key=f"plan-change-{request.reference}-1",
            )
        record_event(request, "supplier_work_started", before=request.status, after=request.status)
        return settle(request)


SCHEDULER_BATCH = 200


def _scheduler_failed(request, stats, exc) -> None:
    """Count a scheduler error; at the limit, hand the change to Operations.

    Never retried forever and never silently dropped: after
    PLAN_CHANGE_SCHEDULER_MAX_FAILURES consecutive errors the change goes to
    MANUAL_REVIEW (the exception queue) with the reason.
    """
    stats.failed(request.reference, exc)
    limit = getattr(settings, "PLAN_CHANGE_SCHEDULER_MAX_FAILURES", 3)
    try:
        with transaction.atomic():
            locked = _locked(request)
            locked.scheduler_failures += 1
            locked.save(update_fields=["scheduler_failures", "updated_at"])
            if locked.scheduler_failures >= limit and S.MANUAL_REVIEW in ALLOWED.get(locked.status, ()):
                transition(locked, S.MANUAL_REVIEW,
                           reason=f"Scheduler failed {locked.scheduler_failures} times: {str(exc)[:150]}")
                stats.add("sent_to_review")
    except Exception:  # never let the bookkeeping stop the run
        logger.exception("Could not record scheduler failure for %s", request.reference)


def _scheduler_ok(request) -> None:
    if request.scheduler_failures:
        R.objects.filter(pk=request.pk).update(scheduler_failures=0)


def process_due(now=None) -> dict:
    """Run by `manage.py process_plan_changes` (cron, e.g. every 15 minutes).

    Safe to run while another run, a webhook or a staff action touches the
    same change: every step re-reads the change under a row lock and checks
    its state first, and the supplier work item has a fixed idempotency key,
    so repeats create nothing twice (V1.2 QA-13). Each change is handled on
    its own; one failure never stops the others. Never contacts Transatel.
    """
    from core.jobs import JobStats

    now = now or timezone.now()
    stats = JobStats("process_plan_changes")
    due = R.objects.filter(status=S.SCHEDULED, supplier_state=SUP.NOT_STARTED,
                           cancel_cutoff_at__lte=now).order_by("cancel_cutoff_at")[:SCHEDULER_BATCH]
    for request in due:
        try:
            after = start_supplier_work(request)
        except Exception as exc:
            _scheduler_failed(request, stats, exc)
            continue
        _scheduler_ok(request)
        stats.add("started", int(after.supplier_state != SUP.NOT_STARTED))

    waiting = (R.objects.filter(status__in=[S.SCHEDULED, S.SUPPLIER_PENDING, S.BILLING_PENDING],
                                effective_date__lte=uk_today())
               .exclude(supplier_state=SUP.NOT_STARTED).order_by("effective_date")[:SCHEDULER_BATCH])
    for request in waiting:
        before = request.status
        try:
            with transaction.atomic():
                after = settle(_locked(request))
        except Exception as exc:
            _scheduler_failed(request, stats, exc)
            continue
        _scheduler_ok(request)
        stats.add("settled", int(after.status != before))

    stats.log()
    return {"started": stats.counts.get("started", 0), "settled": stats.counts.get("settled", 0),
            "failed": len(stats.failures), "sent_to_review": stats.counts.get("sent_to_review", 0)}


# ── Operations and Finance actions ───────────────────────────────────────


def confirm_network(request, *, actor, evidence: str, correlation_id: str = ""):
    """Operations record the network partner's confirmation, with evidence."""
    _require(actor, OPERATE_PERM, "confirm network changes")
    if not (evidence or "").strip():
        raise PlanChangeError("EVIDENCE_REQUIRED", "Record the Auriga ticket or supplier reference first.", 422)
    with transaction.atomic():
        request = _locked(request)
        if not request.dry_run and not (settings.PLAN_CHANGE_MANUAL_PILOT_ENABLED
                                        or settings.PLAN_CHANGE_SUPPLIER_WRITES_ENABLED):
            raise PlanChangeError(
                "SUPPLIER_CHANGES_PAUSED",
                "Real plan changes on the network need an approved pilot window. Nothing was recorded.", 503)
        if request.supplier_state != SUP.WAITING or request.is_terminal:
            raise PlanChangeError("NOT_WAITING_FOR_NETWORK", "This change isn't waiting for the network.")
        _require_lock(request)
        request.supplier_state = SUP.CONFIRMED
        request.network_effective_at = timezone.now()
        request.network_confirmed_by = actor
        request.network_evidence = evidence.strip()[:255]
        request.save(update_fields=["supplier_state", "network_effective_at", "network_confirmed_by",
                                    "network_evidence", "updated_at"])
        request.commands.filter(status=PlanChangeSupplierCommand.Status.PENDING).update(
            status=PlanChangeSupplierCommand.Status.ACKNOWLEDGED, correlation_id=correlation_id[:128],
            updated_at=timezone.now())
        record_event(request, "network_confirmed", actor=actor, role="operations",
                     before=request.status, after=request.status, evidence=request.network_evidence)
        return settle(request, actor=actor, role="operations")


def network_failed(request, *, actor, reason: str):
    _require(actor, OPERATE_PERM, "record network failures")
    with transaction.atomic():
        request = _locked(request)
        if request.supplier_state != SUP.WAITING:
            raise PlanChangeError("NOT_WAITING_FOR_NETWORK", "This change isn't waiting for the network.")
        request.supplier_state = SUP.FAILED
        request.save(update_fields=["supplier_state", "updated_at"])
        request.commands.filter(status=PlanChangeSupplierCommand.Status.PENDING).update(
            status=PlanChangeSupplierCommand.Status.FAILED, updated_at=timezone.now())
        return transition(request, S.MANUAL_REVIEW, actor=actor, role="operations",
                          reason=f"Network partner: {reason or 'failed'}")


def approve_billing(request, *, actor, evidence: str):
    """Finance confirms the new price is posted (verified commercial posting)."""
    _require(actor, BILLING_PERM, "approve the billing check")
    if not (evidence or "").strip():
        raise PlanChangeError("EVIDENCE_REQUIRED", "Record the billing / ledger reference first.", 422)
    with transaction.atomic():
        request = _locked(request)
        if request.billing_state != BILL.WAITING or request.is_terminal:
            raise PlanChangeError("NOT_WAITING_FOR_BILLING", "This change isn't waiting for the billing check.")
        request.billing_state = BILL.APPROVED
        request.billing_approved_by = actor
        request.billing_evidence = evidence.strip()[:255]
        request.save(update_fields=["billing_state", "billing_approved_by", "billing_evidence", "updated_at"])
        record_event(request, "billing_approved", actor=actor, role="finance",
                     before=request.status, after=request.status, evidence=request.billing_evidence)
        return settle(request, actor=actor, role="finance")


def reject_billing(request, *, actor, reason: str):
    _require(actor, BILLING_PERM, "reject the billing check")
    if not (reason or "").strip():
        raise PlanChangeError("REASON_REQUIRED", "Say why the billing check failed.", 422)
    with transaction.atomic():
        request = _locked(request)
        if request.billing_state != BILL.WAITING:
            raise PlanChangeError("NOT_WAITING_FOR_BILLING", "This change isn't waiting for the billing check.")
        request.billing_state = BILL.REJECTED
        request.save(update_fields=["billing_state", "updated_at"])
        return transition(request, S.MANUAL_REVIEW, actor=actor, role="finance", reason=f"Billing: {reason}")


def to_manual_review(request, *, actor, reason: str):
    _require(actor, OPERATE_PERM, "move changes to review")
    with transaction.atomic():
        return transition(_locked(request), S.MANUAL_REVIEW, actor=actor, role="operations",
                          reason=reason or "Moved to review by Operations")


def resume(request, *, actor):
    """Back from review into the normal flow, if nothing has failed."""
    _require(actor, OPERATE_PERM, "resume changes")
    with transaction.atomic():
        request = _locked(request)
        if request.status != S.MANUAL_REVIEW:
            raise PlanChangeError("NOT_IN_REVIEW", "Only a change in review can be resumed.")
        if request.supplier_state == SUP.FAILED or request.billing_state == BILL.REJECTED:
            raise PlanChangeError("CANNOT_RESUME", "The network or billing check failed: mark it failed instead.")
        _require_lock(request)
        if request.supplier_state == SUP.NOT_STARTED:
            # Supplier work hasn't begun: the scheduler starts it at the cut-off.
            return transition(request, S.SCHEDULED, actor=actor, role="operations")
        target = S.SCHEDULED if uk_today() < request.effective_date else S.SUPPLIER_PENDING
        transition(request, target, actor=actor, role="operations")
        return settle(request, actor=actor, role="operations")


def mark_failed(request, *, actor, reason: str):
    _require(actor, OPERATE_PERM, "mark changes as failed")
    if not (reason or "").strip():
        raise PlanChangeError("REASON_REQUIRED", "Say why the change failed.", 422)
    with transaction.atomic():
        request = _locked(request)
        if request.supplier_state == SUP.CONFIRMED and not request.dry_run:
            raise PlanChangeError(
                "NETWORK_ALREADY_CHANGED",
                "The network has already confirmed this change, so it can't simply fail: correct it on the "
                "network first and record that in the ops note.")
        return transition(request, S.FAILED, actor=actor, role="operations", reason=reason)


def can_cancel(request) -> bool:
    return (request.status in (S.CUSTOMER_ACCEPTED, S.SCHEDULED, S.MANUAL_REVIEW, S.BLOCKED)
            and request.supplier_state == SUP.NOT_STARTED and timezone.now() < request.cancel_cutoff_at)


def cancel(request, *, actor, by_customer: bool, reason: str = ""):
    """Cancel before the cut-off. After it, the exception workflow applies (C3)."""
    if not by_customer:
        _require(actor, OPERATE_PERM, "cancel changes")
    with transaction.atomic():
        request = _locked(request)
        if not can_cancel(request):
            raise PlanChangeError(
                "CANCEL_NOT_ALLOWED",
                "This change can no longer be cancelled online because it's already being processed. "
                "Please contact our support team.")
        return transition(request, S.CANCELLED, actor=actor, role="customer" if by_customer else "operations",
                          reason=reason or ("Cancelled by the customer" if by_customer else "Cancelled by Operations"))
