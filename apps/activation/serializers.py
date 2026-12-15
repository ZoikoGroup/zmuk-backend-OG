from datetime import date

from rest_framework import serializers

from .models import SimActivation
from .utils import normalise_email


def _six_digits(value: str) -> str:
    value = (value or "").strip()
    if not value.isdigit() or len(value) != 6:
        raise serializers.ValidationError("OTP must be exactly 6 digits.")
    return value


class OtpRequestSerializer(serializers.Serializer):
    email = serializers.EmailField()

    def validate_email(self, value):
        return normalise_email(value)


class OtpVerifySerializer(serializers.Serializer):
    email = serializers.EmailField()
    otp = serializers.CharField()

    def validate_email(self, value):
        return normalise_email(value)

    def validate_otp(self, value):
        return _six_digits(value)


class SimActivationSerializer(serializers.ModelSerializer):

    simSerial = serializers.CharField(source="sim_serial")
    firstName = serializers.CharField(source="first_name")
    lastName = serializers.CharField(source="last_name")
    zoikoPackage = serializers.CharField(source="zoiko_package")
    # Still accepted from the current frontend, but never saved: the code is
    # checked through the verified EmailOtp, which stores only a hash.
    otp = serializers.CharField(write_only=True)

    class Meta:
        model = SimActivation

        fields = [
            "username",
            "email",
            "otp",
            "simSerial",
            "title",
            "firstName",
            "lastName",
            "dob",
            "zoikoPackage",
            "country",
            "postcode",
            "city",
            "address",
        ]

    def validate_email(self, value):
        return normalise_email(value)

    def validate_otp(self, value):
        return _six_digits(value)

    # DRF looks validators up by the serializer field name (`simSerial`), not
    # the model field (`sim_serial`); the old `validate_sim_serial` never ran.
    def validate_simSerial(self, value):
        value = value.replace(" ", "")

        if not value.isdigit():
            raise serializers.ValidationError(
                "SIM Serial Number must contain only digits."
            )

        if len(value) < 18 or len(value) > 22:
            raise serializers.ValidationError(
                "SIM Serial Number must be between 18 and 22 digits."
            )

        return value

    def validate_dob(self, value):
        today = date.today()

        age = (
            today.year
            - value.year
            - ((today.month, today.day) < (value.month, value.day))
        )

        if age < 18:
            raise serializers.ValidationError(
                "You must be at least 18 years old."
            )

        return value

    def create(self, validated_data):
        validated_data.pop("otp", None)
        return super().create(validated_data)


# ── /api/v1/activation/ (CTO ZMUK-ACT-001): only the fields that matter ──────
# Guest: order reference, purchase email, the code, optionally the ICCID. No
# name, address, postcode, date of birth or username (D8, minimum data).


class GuestStartSerializer(serializers.Serializer):
    order_ref = serializers.CharField(max_length=30)
    email = serializers.EmailField()

    def validate_email(self, value):
        return normalise_email(value)


class GuestVerifySerializer(GuestStartSerializer):
    otp = serializers.CharField()

    def validate_otp(self, value):
        return _six_digits(value)


class SimMatchSerializer(serializers.Serializer):
    iccid = serializers.CharField(max_length=40, trim_whitespace=True)
    # Signed-in customers say which of their orders; a guest pass is one order.
    order_ref = serializers.CharField(max_length=30, required=False, allow_blank=True)


class AssistanceSerializer(serializers.Serializer):
    kind = serializers.CharField(max_length=20)
    order_ref = serializers.CharField(max_length=30, required=False, allow_blank=True)
