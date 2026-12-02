"""Approved customer wording and contract documents for plan changes.

Engineering never writes this text (CTO v1.0 Part B, Contract Recovery
v2.3). Until Legal supplies it:

* there is no approved consent wording, and
* there is no approved plan-change contract pack,

so a live quote is never self-service: it says why (CONSENT_UNAVAILABLE /
DOCUMENTS_UNAVAILABLE). Dry runs use clearly-labelled placeholders so the
journey can be tested end to end.

When Legal approves the wording, add it to CONSENT_WORDING under its version
and set PLAN_CHANGE_CONSENT_VERSION. When the contract pack exists, make
`documents_available` return True and serve the documents.
"""

from django.conf import settings

from .gate import DRY_RUN

# version -> approved consent statement. Empty: nothing approved yet.
CONSENT_WORDING: dict[str, str] = {}

DRY_RUN_CONSENT_VERSION = "DRY-RUN"
DRY_RUN_CONSENT = "DRY RUN — no consent wording has been approved. Nothing will change on this line."

REQUIRED_DOCUMENTS = ("contract_summary", "contract_information")


def consent(mode: str) -> tuple[str, str] | None:
    """(version, statement) the customer must accept, or None if not approved."""
    if mode == DRY_RUN:
        return DRY_RUN_CONSENT_VERSION, DRY_RUN_CONSENT
    version = getattr(settings, "PLAN_CHANGE_CONSENT_VERSION", "")
    statement = CONSENT_WORDING.get(version)
    return (version, statement) if version and statement else None


def documents_available(mode: str) -> bool:
    """Whether the approved plan-change contract pack can be issued."""
    return mode == DRY_RUN  # dry runs simulate the documents; no approved pack exists yet


def documents(mode: str) -> list[dict]:
    if mode == DRY_RUN:
        return [{"type": t, "version": "DRY-RUN", "download_url": None, "dry_run": True} for t in REQUIRED_DOCUMENTS]
    return []
