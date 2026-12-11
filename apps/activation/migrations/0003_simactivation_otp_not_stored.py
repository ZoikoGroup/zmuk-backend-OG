"""Stop storing the activation OTP in plain text (Activate your SIM, Phase A).

The submitted 6-digit code used to be saved on every SimActivation row, while
EmailOtp only ever keeps a hash. The column is now optional and no longer
written.

Codes already stored are deliberately NOT cleared here: under CTO decision
ZMUK-ACT-001 D10 the historic rows are frozen and kept as possible incident
evidence until the DPO approves their retention and disposal.
"""

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("activation", "0002_emailotp"),
    ]

    operations = [
        migrations.AlterField(
            model_name="simactivation",
            name="otp",
            field=models.CharField(blank=True, default="", max_length=8),
        ),
    ]
