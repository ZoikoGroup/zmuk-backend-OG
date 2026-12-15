"""Help requests from the Activate-your-SIM page (section 04 "assistance").

A case is created only for a genuine problem, once: asking again while a case
of that kind is open returns the same case (A09). It never activates, claims
or retries anything at Transatel. The team gets a references-only alert.
"""

import logging

from django.db import IntegrityError, transaction

from ..models import ActivationAssistanceCase as Case
from . import status as status_service

logger = logging.getLogger("apps.activation")


class HelpRefused(Exception):
    def __init__(self, code: str, message: str, http_status: int = 409):
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status


def _alert(case_pk: int) -> None:
    from core.notify import notify_team_of_activation_help

    case = Case.objects.get(pk=case_pk)
    notify_team_of_activation_help(case.reference, case.order_ref, case.get_kind_display(), case.channel)


def request_help(*, kind: str, channel: str, order_status: dict | None, order_ref: str = "",
                 user=None, sim_match_failed: bool = False) -> tuple[Case, bool]:
    """Returns (case, created)."""
    if kind not in Case.Kind.values:
        raise HelpRefused("VALIDATION_ERROR", "Choose what you need help with.", 400)
    if kind == Case.Kind.STILL_PENDING and order_status and order_status.get("state") in (
            status_service.SIM_ACTIVE, status_service.ESIM_SETUP_IN_MYZOIKO, status_service.NO_SIM_IN_ORDER):
        raise HelpRefused("HELP_NOT_NEEDED", "Your SIM is already active, so there's nothing pending.")
    if kind == Case.Kind.SIM_NOT_MATCHED and channel == Case.Channel.GUEST and not sim_match_failed:
        raise HelpRefused("HELP_NOT_NEEDED", "Check your SIM number on this page first.")

    subject_key = order_ref or f"user:{user.pk}"
    existing = Case.objects.filter(subject_key=subject_key, kind=kind, status__in=Case.OPEN_STATUSES).first()
    if existing is not None:
        return existing, False

    evidence = {}
    if order_status:
        evidence = {
            "order_state": order_status.get("state"),
            "sim_states": [s.get("state") for s in order_status.get("sims", [])],
        }
    if kind == Case.Kind.SIM_NOT_MATCHED:
        evidence["sim_match_failed"] = True

    try:
        with transaction.atomic():
            case = Case.objects.create(
                subject_key=subject_key, order_ref=order_ref, user=user, channel=channel,
                kind=kind, evidence=evidence,
            )
    except IntegrityError:
        # Two requests raced: the other one created it.
        return Case.objects.get(subject_key=subject_key, kind=kind, status__in=Case.OPEN_STATUSES), False

    transaction.on_commit(lambda: _safe_alert(case.pk))
    return case, True


def _safe_alert(case_pk: int) -> None:
    try:
        _alert(case_pk)
    except Exception:
        logger.exception("Could not alert the team about activation help case %s", case_pk)
