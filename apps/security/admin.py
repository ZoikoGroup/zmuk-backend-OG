from django import forms
from django.contrib import admin, messages

from .models import AccountSecurityEvent, SessionRevocation, UserSecurity, SuspiciousReport
from .sessions import sign_out_everywhere


@admin.register(UserSecurity)
class UserSecurityAdmin(admin.ModelAdmin):
    list_display = ("user", "two_fa_enabled", "updated_at")
    search_fields = ("user__username", "user__email")


@admin.register(SuspiciousReport)
class SuspiciousReportAdmin(admin.ModelAdmin):
    list_display = ("user", "created_at")
    search_fields = ("user__username", "user__email", "note")


class SignOutForm(forms.ModelForm):
    reason = forms.CharField(
        widget=forms.Textarea(attrs={"rows": 3}),
        help_text="Required. Why the customer is being signed out, e.g. the incident or case reference.",
    )

    class Meta:
        model = SessionRevocation
        fields = ("user", "reason")


@admin.register(SessionRevocation)
class SessionRevocationAdmin(admin.ModelAdmin):
    """Security staff: Add = sign that customer out of all devices now.

    Needs the "Can add sign-out record" permission (give it to the Security
    team only). Existing records are read-only audit and can't be deleted.
    """

    form = SignOutForm
    raw_id_fields = ("user",)
    list_display = ("user", "source", "actor", "tokens_revoked", "customer_notified", "created_at")
    list_filter = ("source",)
    search_fields = ("user__username", "user__email", "reason")
    readonly_fields = ("user", "source", "actor", "reason", "tokens_revoked", "ip_address", "user_agent",
                       "customer_notified", "created_at")

    def get_readonly_fields(self, request, obj=None):
        return self.readonly_fields if obj is not None else ()

    def get_fields(self, request, obj=None):
        return ("user", "reason") if obj is None else self.readonly_fields

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def save_model(self, request, obj, form, change):
        if change:
            return
        sign_out_everywhere(obj.user, source=SessionRevocation.Source.SECURITY_STAFF, actor=request.user,
                            reason=form.cleaned_data["reason"], request=request, record=obj)
        messages.info(request, f"{obj.user} has been signed out of all devices ({obj.tokens_revoked} token(s) removed).")


@admin.register(AccountSecurityEvent)
class AccountSecurityEventAdmin(admin.ModelAdmin):
    """Read-only: recorded automatically, never edited by hand."""

    list_display = ("user", "kind", "occurred_at")
    list_filter = ("kind",)
    search_fields = ("user__username", "user__email")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
