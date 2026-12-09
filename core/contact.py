"""The one support contact record (CT-004 Engineering Handoff §02).

Every customer message, email and API response that gives our phone number
reads it from here (settings.SUPPORT_CONTACT), so the number and hours can
never differ between pages. Templates use `{% load support_contact %}`.

Bank holidays, the after-hours route and the review owner are empty until CX
and Network Operations approve them; while the after-hours route is empty
customers are told the line is staffed only in the hours shown, never that
help is available around the clock.
"""

from django.conf import settings

DEFAULTS = {
    "phone": "+44 207 164 6399",
    "tel": "+442071646399",
    "hours": "Mon–Fri 08:00–20:00; Sat 09:00–17:00 UK time",
    "url": "https://zoikomobile.co.uk/contact-us",
    "email": "info@zoikomobile.co.uk",
    "bank_holidays": "",
    "after_hours": "",
    "review_owner": "",
}

# Engineering wording for CX to review: the actual limitation (handoff §02).
NO_AFTER_HOURS = "Our phone line is staffed only during the hours shown."


REQUIRED = ("phone", "tel", "hours", "url", "email")


def support_contact() -> dict:
    """The configured record over the defaults. A blank required value (e.g.
    an empty environment variable) keeps the default, so a message never
    reads "Please call ."."""
    data = dict(DEFAULTS)
    for key, value in (getattr(settings, "SUPPORT_CONTACT", None) or {}).items():
        if value is None or (key in REQUIRED and not str(value).strip()):
            continue
        data[key] = value
    return data


def phone() -> str:
    return support_contact()["phone"]


def customer_view() -> dict:
    """The contact block sent to the frontend and used in emails."""
    c = support_contact()
    return {
        "url": c["url"],
        "phone": c["phone"],
        "tel": c["tel"],
        "hours": c["hours"],
        "bank_holidays": c["bank_holidays"] or None,
        "after_hours": c["after_hours"] or None,
        "after_hours_note": None if c["after_hours"] else NO_AFTER_HOURS,
    }
