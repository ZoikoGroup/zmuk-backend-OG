"""`{% load support_contact %}` → {% support_phone %}, {% support_hours %}, {% support_email %}."""

from django import template

from core.contact import support_contact

register = template.Library()


@register.simple_tag
def support_phone():
    return support_contact()["phone"]


@register.simple_tag
def support_hours():
    return support_contact()["hours"]


@register.simple_tag
def support_email():
    return support_contact()["email"]
