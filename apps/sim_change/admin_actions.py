"""Network Ops / Security work-queue actions shown on a case in the admin.

Each action: who may do it (permission key in services.operations.PERM),
when it applies (`available`), the form it asks for, and the service call.
There is deliberately no action that confirms a swap or marks service ready:
only a supplier read can (CTO v2.0 §5, Addendum v2.1 acceptance test 5).
"""

import uuid
from dataclasses import dataclass
from typing import Callable

from django import forms

from .models import (
    CourierCheck, EsimFulfilment, HandoverException, IncidentCommand, LineSecurityIncident, PhysicalFulfilment,
    ProviderCommand, ReplacementReason, SimTypeChangeCase, StepUpGrant, SwapSimStock,
)
from . import states
from .services import address, esim_access, incidents, operations

S = SimTypeChangeCase.Status
P = PhysicalFulfilment
E = EsimFulfilment


class VerificationForm(forms.Form):
    method = forms.ChoiceField(choices=StepUpGrant.Method.choices, initial=StepUpGrant.Method.SUPERVISED_SUPPORT)
    assurance = forms.ChoiceField(choices=StepUpGrant.Assurance.choices, label="Outcome")
    policy_version = forms.CharField(max_length=32, help_text="Version of the Security-approved procedure you followed.")
    external_reference = forms.CharField(max_length=128, required=False,
                                         help_text="Call or ticket reference. No passwords, codes or ID images.")
    risk_decision_id = forms.CharField(max_length=64, required=False)


class ConfirmForm(forms.Form):
    confirm = forms.BooleanField(label="I confirm")


class NoteForm(forms.Form):
    note = forms.CharField(widget=forms.Textarea(attrs={"rows": 3}), max_length=255)


class ReserveStockForm(forms.Form):
    supplier_check_reference = forms.CharField(
        max_length=128, help_text="Auriga check / ticket confirming this is an unassigned Swap SIM in our pool.",
    )
    stock = forms.ModelChoiceField(queryset=SwapSimStock.objects.none(), required=False,
                                   help_text="Leave empty to take the oldest eligible Swap SIM.")

    def __init__(self, *args, case=None, **kwargs):
        super().__init__(*args, **kwargs)
        if case is not None:
            self.fields["stock"].queryset = SwapSimStock.objects.filter(
                tenant=case.tenant, status=SwapSimStock.Status.AVAILABLE, sim_format=case.to_type,
            ).select_related("sim")


class DispatchForm(forms.Form):
    carrier = forms.CharField(max_length=64)
    tracking_reference = forms.CharField(max_length=64)


class EsimAccessForm(forms.Form):
    policy_version = forms.CharField(max_length=32, help_text="Version of the Security-approved procedure you followed.")
    external_reference = forms.CharField(max_length=128, required=False, label="Call / ticket reference")
    supplier_operation_reference = forms.CharField(
        max_length=128, required=False,
        help_text="Only when re-issuing after a problem: reference of the controlled supplier operation "
                  "(e.g. new Swap eSIM).",
    )


class CourierCheckForm(forms.Form):
    tracking_reference_checked = forms.CharField(
        max_length=64, label="Tracking reference you looked up",
        help_text="Open the courier's own tracking page for this case's parcel. Don't copy what we recorded.",
    )
    outcome = forms.ChoiceField(choices=CourierCheck.Outcome.choices, label="What the courier's record shows")
    destination_matches = forms.BooleanField(
        required=False, label="Delivery destination matches the approved address",
    )
    evidence_reference = forms.CharField(max_length=128, help_text="Screenshot / proof-of-delivery / ticket reference.")
    note = forms.CharField(max_length=255, required=False)


class ExceptionRequestForm(forms.Form):
    method = forms.ChoiceField(choices=HandoverException.Method.choices)
    reason = forms.CharField(widget=forms.Textarea(attrs={"rows": 3}), max_length=255,
                             help_text="Why the handover is genuine despite the problems shown.")
    evidence_reference = forms.CharField(max_length=128, required=False)


class ExecuteForm(forms.Form):
    target_iccid = forms.CharField(max_length=32, label="ICCID of the SIM swapped in Auriga")
    ticket_reference = forms.CharField(max_length=64)
    correlation_id = forms.CharField(max_length=128, required=False, label="Supplier correlation / transaction ID")


@dataclass
class Action:
    key: str
    label: str
    perm: str
    available: Callable[[SimTypeChangeCase], bool]
    form: type
    run: Callable  # (case, user, cleaned) -> str message
    shows_address: bool = False


def _pending_grant(case):
    return operations.pending_approvals().filter(case=case).first()


def _manual_command(case):
    command = operations.open_command(case)
    return command if command and command.channel == ProviderCommand.Channel.MANUAL_AURIGA else None


# ── when each action applies ──

def _can_verify(c):
    return c.status == S.VERIFY_REQUIRED and _pending_grant(c) is None


def _can_approve(c):
    return c.status == S.VERIFY_REQUIRED and _pending_grant(c) is not None


def _can_dispatch(c):
    return (c.to_type == "psim" and c.status == S.STOCK_RESERVED
            and c.physical_fulfilment in (P.NOT_STARTED, P.AWAITING_DISPATCH, P.EXCEPTION))


def _can_authorise(c):
    return c.status == S.STOCK_RESERVED and (c.to_type == "esim" or c.physical_fulfilment == P.RECEIPT_CONFIRMED)


def _can_check_courier(c):
    return c.is_open and c.to_type == "psim" and c.physical_fulfilment in (P.SHIPPED, P.DELIVERED, P.RECEIPT_CONFIRMED)


def _pending_exception(c):
    return c.handover_exceptions.filter(approved_at__isnull=True, withdrawn_at__isnull=True).first()


def _can_request_exception(c):
    return c.status == S.HOLD_REVIEW and _pending_exception(c) is None


def _can_approve_exception(c):
    return c.status == S.HOLD_REVIEW and _pending_exception(c) is not None


def _can_execute(c):
    return c.status == S.PROVIDER_PENDING and _manual_command(c) is not None


def _can_release(c):
    return c.status in (S.HOLD_FRAUD, S.HOLD_CUSTOMER, S.SUPPORT_REQUIRED) and bool(c.held_from_status)


def _can_cancel(c):
    return S.CANCELLED in states.allowed_targets(c) and not c.supplier_submitted


# ── what each action does (returns the message shown to staff) ──

def _verify(case, user, d):
    grant = operations.record_verification(
        case, agent=user, method=d["method"], assurance=d["assurance"], policy_version=d["policy_version"],
        external_reference=d["external_reference"], risk_decision_id=d["risk_decision_id"],
    )
    if grant.assurance_result == StepUpGrant.Assurance.PASSED and grant.risk_tier == "high":
        return "Verification recorded. High-risk: a Security / Fraud colleague must approve it."
    return "Verification recorded."


def _approve(case, user, d):
    operations.approve_verification(_pending_grant(case), approver=user)
    return "Verification approved; the customer has been asked to confirm."


def _reserve(case, user, d):
    operations.reserve_stock(case, actor=user, supplier_check_reference=d["supplier_check_reference"],
                             stock_row=d["stock"])
    return "Replacement SIM reserved."


def _clear_review(case, user, d):
    operations.clear_address_review(case, reviewer=user, note=d["note"])
    return "Address review cleared."


def _dispatch(case, user, d):
    operations.record_dispatch(case, actor=user, carrier=d["carrier"], tracking_reference=d["tracking_reference"])
    return "Dispatch recorded."


def _delivered(case, user, d):
    operations.record_delivered(case, actor=user)
    return "Delivery recorded."


def _delivery_exception(case, user, d):
    operations.record_delivery_exception(case, actor=user, reason=d["note"])
    return "Delivery exception recorded."


def _courier_check(case, user, d):
    check = operations.record_courier_check(
        case, actor=user, tracking_reference_checked=d["tracking_reference_checked"], outcome=d["outcome"],
        destination_matches=d["destination_matches"], evidence_reference=d["evidence_reference"], note=d["note"],
    )
    case.refresh_from_db()
    if case.status == S.HOLD_REVIEW:
        return "Courier check recorded. It shows a problem, so the request is now in enhanced review."
    return f"Courier check recorded ({check.get_outcome_display()})."


def _request_exception(case, user, d):
    exception = operations.request_handover_exception(
        case, actor=user, method=d["method"], reason=d["reason"], evidence_reference=d["evidence_reference"],
    )
    return ("Exception requested for: " + ", ".join(exception.covered_codes)
            + ". A different Security / Fraud colleague must approve it.")


def _approve_exception(case, user, d):
    operations.approve_handover_exception(_pending_exception(case), actor=user)
    return "Exception approved by a second person; the request has resumed."


def _authorise(case, user, d):
    operations.authorise(case, actor=user, reason=d["note"])
    return "Swap authorised for execution."


def _execute(case, user, d):
    operations.record_execution(_manual_command(case), actor=user, target_iccid=d["target_iccid"],
                                ticket_reference=d["ticket_reference"], correlation_id=d["correlation_id"])
    return "Execution recorded. The swap is confirmed only when the supplier read proves it."


def _release(case, user, d):
    operations.release_hold(case, actor=user, note=d["note"])
    return "Hold released."


def _cancel(case, user, d):
    operations.staff_cancel(case, actor=user, reason=d["note"])
    return "Request cancelled."


RECHECK_MESSAGES = {
    "confirmed": "The supplier confirms the new SIM; the line has been switched.",
    "pending": "The supplier doesn't show the swap yet. Check again later.",
    "unknown": "The supplier couldn't be read. Try again later.",
    "reconciliation": "The swap isn't visible in the expected time; the case is under reconciliation.",
    "split_brain": "The old SIM is detached but the new one isn't confirmed. Escalate to the supplier now.",
}


def _recheck(case, user, d):
    outcome = operations.recheck_supplier(case, actor=user)
    return RECHECK_MESSAGES.get(outcome, f"Supplier check: {outcome}.")


def _close_not_swapped(case, user, d):
    operations.close_not_swapped(case, actor=user, note=d["note"])
    return "Closed as failed: the supplier read shows the swap did not happen."


def _close(case, user, d):
    operations.close_completed(case, actor=user, note=d["note"])
    return "Request closed."


def _can_issue_esim(c):
    if c.to_type != "esim" or c.status not in (S.SUPPLIER_BINDING_CONFIRMED, S.SERVICE_READY):
        return False
    if c.esim_fulfilment == E.ACCESS_READY:
        return esim_access.valid_access_grant(c) is None  # expired unused access can be re-issued
    return c.esim_fulfilment in (E.NOT_STARTED, E.EXCEPTION)


def _issue_esim(case, user, d):
    grant = esim_access.issue_access(
        case, agent=user, policy_version=d["policy_version"], external_reference=d["external_reference"],
        supplier_operation_reference=d["supplier_operation_reference"],
    )
    return f"eSIM setup access issued; the customer must open it within {esim_access.access_minutes()} minutes " \
           f"(expires {grant.expires_at:%H:%M})."


def _esim_exception(case, user, d):
    esim_access.record_exception(case, actor=user, reason=d["note"])
    return "eSIM setup problem recorded; any unused access was withdrawn."


def _verify_install(case, user, d):
    esim_access.verify_installation(case, actor=user, note=d["note"])
    return "Installation verified."


ACTIONS = [
    Action("verify", "Record identity verification", "verify", _can_verify, VerificationForm, _verify),
    Action("approve", "Approve high-risk verification", "approve", _can_approve, ConfirmForm, _approve),
    Action("reserve_stock", "Reserve replacement SIM", "stock", lambda c: c.status == S.CASE_ACCEPTED,
           ReserveStockForm, _reserve),
    Action("clear_address_review", "Clear delivery address review", "fraud",
           lambda c: c.is_open and address.REVIEW_FLAG in c.risk_flags, NoteForm, _clear_review, shows_address=True),
    Action("dispatch", "Record dispatch", "fulfil", _can_dispatch, DispatchForm, _dispatch, shows_address=True),
    Action("delivered", "Courier reports delivered", "fulfil",
           lambda c: c.is_open and c.physical_fulfilment == P.SHIPPED, ConfirmForm, _delivered),
    Action("delivery_exception", "Delivery problem (lost, returned...)", "fulfil",
           lambda c: c.is_open and c.physical_fulfilment in (P.AWAITING_DISPATCH, P.SHIPPED, P.DELIVERED),
           NoteForm, _delivery_exception),
    Action("courier_check", "Record courier tracking check", "courier", _can_check_courier, CourierCheckForm,
           _courier_check, shows_address=True),
    Action("request_exception", "Handover exception: request (person 1 of 2)", "fraud", _can_request_exception,
           ExceptionRequestForm, _request_exception),
    Action("approve_exception", "Handover exception: approve (person 2 of 2)", "fraud", _can_approve_exception,
           ConfirmForm, _approve_exception),
    Action("authorise", "Authorise SIM swap", "authorise", _can_authorise, NoteForm, _authorise),
    Action("execute", "Record executed Auriga swap", "execute", _can_execute, ExecuteForm, _execute),
    Action("recheck", "Re-check with supplier now", "execute",
           lambda c: c.status in (S.SWAP_IN_PROGRESS, S.RECONCILIATION_REQUIRED), ConfirmForm, _recheck),
    Action("close_not_swapped", "Close: supplier shows no swap", "authorise",
           lambda c: c.status == S.RECONCILIATION_REQUIRED, NoteForm, _close_not_swapped),
    Action("issue_esim_access", "Issue eSIM setup access", "verify", _can_issue_esim, EsimAccessForm, _issue_esim),
    Action("esim_exception", "eSIM setup problem", "fulfil",
           lambda c: c.is_open and c.esim_fulfilment in (E.ACCESS_READY, E.ACCESS_ISSUED, E.INSTALLATION_REPORTED),
           NoteForm, _esim_exception),
    Action("verify_install", "Installation verified (e.g. test call)", "fulfil",
           lambda c: c.is_open and c.esim_fulfilment in (E.ACCESS_ISSUED, E.INSTALLATION_REPORTED),
           NoteForm, _verify_install),
    Action("close", "Close request (service confirmed)", "cases",
           lambda c: c.status == S.SERVICE_READY, NoteForm, _close),
    Action("release_hold", "Release hold", "cases", _can_release, NoteForm, _release),
    Action("cancel", "Cancel request", "cases", _can_cancel, NoteForm, _cancel),
]
BY_KEY = {a.key: a for a in ACTIONS}


def permitted(user, action: Action, case) -> bool:
    key = "fraud" if action.key == "release_hold" and case.status == S.HOLD_FRAUD else action.perm
    return bool(user.is_staff and user.has_perm(operations.PERM[key]))


def actions_for(user, case) -> list:
    return [a for a in ACTIONS if a.available(case) and permitted(user, a, case)]


def make_form(action: Action, case, data=None):
    if action.form is ReserveStockForm:
        return ReserveStockForm(data, case=case)
    return action.form(data)


# ── Lost / stolen incidents (CT-004 V1.2 §2–§4) ──────────────────────────
#
# The same pattern for `LineSecurityIncident`. No step marks a line barred or
# restored by hand: only a supplier read can (`confirm_bar`, `confirm_restore`).
# Who may do what, and "a different person" for the restore, are enforced by
# services.incidents; the buttons only hide what can't apply.

I = LineSecurityIncident.Status
IC = IncidentCommand.Status


class ReasonForm(forms.Form):
    reason = forms.CharField(widget=forms.Textarea(attrs={"rows": 3}), max_length=255)


class AurigaTicketForm(forms.Form):
    ticket_reference = forms.CharField(max_length=64, label="Auriga / Ops ticket reference")
    correlation_id = forms.CharField(max_length=128, required=False, label="Supplier correlation / transaction ID")


class BarExecutionForm(AurigaTicketForm):
    status_before_bar = forms.ChoiceField(
        choices=LineSecurityIncident.LineState.choices, label="What Auriga showed for the line just before the bar",
        help_text="If the line was already suspended or barred, the bar can't be confirmed automatically: a second "
                  "person confirms it from Auriga evidence.",
    )


class BarEvidenceForm(forms.Form):
    evidence_reference = forms.CharField(max_length=128, label="Auriga evidence reference",
                                         help_text="Screen / ticket reference showing the security bar on this SIM.")
    reason = forms.CharField(widget=forms.Textarea(attrs={"rows": 3}), max_length=255,
                             help_text="Why the bar is confirmed although the automatic check couldn't prove it.")


class RestoreRequestForm(forms.Form):
    method = forms.ChoiceField(choices=StepUpGrant.Method.choices, initial=StepUpGrant.Method.SUPERVISED_SUPPORT,
                               label="How you re-verified the customer")
    policy_version = forms.CharField(max_length=32, help_text="Version of the Security-approved procedure you followed.")
    external_reference = forms.CharField(max_length=128, label="Call / ticket reference",
                                         help_text="No passwords, codes or ID images.")
    account_recovered = forms.BooleanField(
        label="The account is back under the customer's control (passwords reset, sessions signed out)",
    )
    reason = forms.CharField(widget=forms.Textarea(attrs={"rows": 3}), max_length=255,
                             help_text="Why service should be restored (e.g. SIM found, replacement bound).")


@dataclass
class IncidentAction:
    key: str
    label: str
    perm: str  # key in services.incidents.PERM
    available: Callable[[LineSecurityIncident], bool]
    form: type
    run: Callable  # (incident, user, cleaned) -> str message


def _incident_command(incident, operation, statuses):
    return incident.commands.filter(operation=operation, status__in=statuses).first()


def _bar_waiting(i):
    # REPORTED carries no command (G9): the bar work item is created when it's recorded.
    return i.status == I.REPORTED and not _incident_command(i, IncidentCommand.Operation.SECURITY_BAR,
                                                            IncidentCommand.OPEN_STATUSES)


def _restore_open(i, statuses):
    return _incident_command(i, IncidentCommand.Operation.SECURITY_RESTORE, statuses) is not None


def _record_bar(i, user, d):
    incidents.record_bar_execution(i, executor=user, ticket_reference=d["ticket_reference"],
                                   status_before_bar=d["status_before_bar"], correlation_id=d["correlation_id"])
    return "Bar recorded. It counts as barred only once a supplier read confirms it: use \"Confirm bar\"."


BAR_RESULT = {
    I.BARRED: "The network confirms the bar. The customer now sees it as barred.",
    I.BAR_UNCONFIRMED: "The supplier read doesn't prove the bar on this SIM. Operations has been alerted; check "
                       "Auriga before sending anything again.",
}


def _read_problems(incident) -> str:
    read = incident.reads.order_by("-created_at", "-id").first()
    if read is None or not read.problems:
        return ""
    return " " + " ".join(incidents.PROBLEMS.get(p, p) for p in read.problems)


def _confirm_bar(i, user, d):
    incident = incidents.confirm_bar(i, actor=user)
    message = BAR_RESULT.get(incident.status, f"Supplier read recorded ({incident.status}).")
    return message if incident.status == I.BARRED else message + _read_problems(incident)


def _confirm_bar_evidence(i, user, d):
    incident = incidents.confirm_bar_with_evidence(i, actor=user, evidence_reference=d["evidence_reference"],
                                                   reason=d["reason"])
    if incident.status == I.BARRED:
        return "Bar confirmed from Auriga evidence and a fresh read. The customer now sees it as barred."
    return "The fresh read doesn't support the bar, so it stays unconfirmed." + _read_problems(incident)


def _bar_refused(i, user, d):
    incidents.record_bar_refusal(i, executor=user, reason=d["reason"])
    return "Bar recorded as refused (not confirmed). Take a supplier read, then use \"Retry bar\"."


def _retry_bar(i, user, d):
    incidents.retry_bar(i, actor=user, reason=d["reason"])
    return "Retry authorised. Network Ops can now record the new bar."


def _withdraw(i, user, d):
    incidents.withdraw(i, actor=user, reason=d["reason"])
    return "Report withdrawn; the line is no longer frozen."


def _request_restore(i, user, d):
    incidents.request_restore(i, actor=user, method=d["method"], policy_version=d["policy_version"],
                              external_reference=d["external_reference"], account_recovered=d["account_recovered"],
                              reason=d["reason"])
    return "Restore requested. A Network Ops Authoriser (a different person) must authorise it."


def _authorise_restore(i, user, d):
    incidents.authorise_restore(i, authoriser=user)
    return "Restore authorised. A third person must carry it out in Auriga."


def _execute_restore(i, user, d):
    incidents.record_restore_execution(i, executor=user, ticket_reference=d["ticket_reference"],
                                       correlation_id=d["correlation_id"])
    return "Restore recorded. The line stays frozen until \"Confirm restore\" reads it active."


def _confirm_restore(i, user, d):
    incident = incidents.confirm_restore(i, actor=user)
    if incident.status == I.RESTORED:
        return "The network shows the line active. Restored; the line is no longer frozen."
    return "The supplier read doesn't show the line active yet. It stays frozen; Operations has been alerted."


def _cancel_restore(i, user, d):
    incidents.cancel_restore(i, actor=user, reason=d["reason"])
    return "Restore cancelled; the bar stays."


def _close_incident(i, user, d):
    incidents.close(i, actor=user, reason=d["reason"])
    return "Incident closed."


INCIDENT_ACTIONS = [
    IncidentAction("record_bar", "Record bar carried out in Auriga", "execute_bar", _bar_waiting,
                   BarExecutionForm, _record_bar),
    IncidentAction("confirm_bar", "Confirm bar (supplier read)", "execute_bar",
                   lambda i: i.status in (I.BAR_PENDING, I.BAR_UNCONFIRMED), ConfirmForm, _confirm_bar),
    IncidentAction("confirm_bar_evidence", "Confirm bar from Auriga evidence (second person)", "execute_bar",
                   lambda i: i.status == I.BAR_UNCONFIRMED and _incident_command(
                       i, IncidentCommand.Operation.SECURITY_BAR, [IC.SENT, IC.UNKNOWN]) is not None,
                   BarEvidenceForm, _confirm_bar_evidence),
    IncidentAction("bar_refused", "Bar refused by the network", "execute_bar",
                   lambda i: i.status in (I.BAR_PENDING, I.BAR_UNCONFIRMED) and _incident_command(
                       i, IncidentCommand.Operation.SECURITY_BAR, [IC.SENT, IC.UNKNOWN]) is not None,
                   ReasonForm, _bar_refused),
    IncidentAction("retry_bar", "Retry bar", "report", lambda i: i.status == I.BAR_UNCONFIRMED,
                   ReasonForm, _retry_bar),
    IncidentAction("withdraw", "Withdraw report (bar not carried out)", "report",
                   lambda i: i.status == I.REPORTED and not i.commands.filter(
                       operation=IncidentCommand.Operation.SECURITY_BAR).exists(),
                   ReasonForm, _withdraw),
    IncidentAction("request_restore", "Restore: request (person 1 of 3)", "request_restore",
                   lambda i: i.status in (I.BARRED, I.SWAPPED) and incidents.restore_enabled(),
                   RestoreRequestForm, _request_restore),
    IncidentAction("authorise_restore", "Restore: authorise (person 2 of 3)", "authorise_restore",
                   lambda i: i.status == I.RESTORE_PENDING and not _restore_open(i, IncidentCommand.OPEN_STATUSES),
                   ConfirmForm, _authorise_restore),
    IncidentAction("execute_restore", "Restore: record Auriga restore (person 3 of 3)", "execute_restore",
                   lambda i: i.status == I.RESTORE_PENDING and _restore_open(i, [IC.PENDING]),
                   AurigaTicketForm, _execute_restore),
    IncidentAction("confirm_restore", "Confirm restore (supplier read)", "execute_restore",
                   lambda i: i.status == I.RESTORE_PENDING and _restore_open(i, [IC.SENT, IC.UNKNOWN]),
                   ConfirmForm, _confirm_restore),
    IncidentAction("cancel_restore", "Cancel restore (bar stays)", "request_restore",
                   lambda i: i.status == I.RESTORE_PENDING and not _restore_open(i, [IC.SENT, IC.UNKNOWN]),
                   ReasonForm, _cancel_restore),
    IncidentAction("close", "Close incident", "request_restore", lambda i: i.status == I.RESTORED,
                   ReasonForm, _close_incident),
]
INCIDENT_BY_KEY = {a.key: a for a in INCIDENT_ACTIONS}


def incident_permitted(user, action: IncidentAction) -> bool:
    return bool(user.is_staff and user.has_perm(incidents.PERM[action.perm]))


def incident_actions_for(user, incident) -> list:
    return [a for a in INCIDENT_ACTIONS if a.available(incident) and incident_permitted(user, a)]


# ── Assisted forms (no existing record yet) ──────────────────────────────


class LineLookupField(forms.CharField):
    """A line by its UUID or its current number (07… or 447…)."""

    def clean(self, value):
        from apps.add_line.models import Line

        value = super().clean(value).strip()
        try:
            return Line.objects.select_related("owner", "sim").get(uuid=uuid.UUID(value))
        except (ValueError, Line.DoesNotExist):
            pass
        digits = "".join(ch for ch in value if ch.isdigit())
        if digits.startswith("0"):
            digits = "44" + digits[1:]
        matches = list(Line.objects.select_related("owner", "sim").filter(current_msisdn=digits)[:2]) if digits else []
        if len(matches) != 1:
            raise forms.ValidationError("No single line matches that UUID or number.")
        return matches[0]


class AssistedReportForm(forms.Form):
    line = LineLookupField(max_length=64, label="Line (UUID or mobile number)")
    reason = forms.ChoiceField(choices=LineSecurityIncident.Reason.choices)
    id_check_reference = forms.CharField(
        max_length=64, label="Identity check reference",
        help_text="The signed ID procedure you followed and its call / ticket reference (V1.2 §6). No ID images.",
    )
    note = forms.CharField(widget=forms.Textarea(attrs={"rows": 3}), max_length=180, required=False)


class AssistedReplacementForm(forms.Form):
    line = LineLookupField(max_length=64, label="Line (UUID or mobile number)")
    reason = forms.ChoiceField(choices=ReplacementReason.choices)
    note = forms.CharField(widget=forms.Textarea(attrs={"rows": 3}), max_length=255,
                           help_text="How the customer contacted us and why. Lost / stolen: the bar must already "
                                     "be network-confirmed.")
    line1 = forms.CharField(max_length=100, required=False, label="Delivery address line 1 (physical SIM only)")
    line2 = forms.CharField(max_length=100, required=False)
    town = forms.CharField(max_length=60, required=False)
    county = forms.CharField(max_length=60, required=False)
    postcode = forms.CharField(max_length=10, required=False)

    def delivery_address(self) -> dict:
        d = self.cleaned_data
        return {k: d.get(k, "") for k in ("line1", "line2", "town", "county", "postcode")}
