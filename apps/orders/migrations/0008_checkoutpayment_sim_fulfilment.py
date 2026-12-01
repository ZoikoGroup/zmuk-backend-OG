# Adds SIM fulfilment tracking to CheckoutPayment. Existing rows get
# sim_status "" (not applicable), so no past order is ever activated
# automatically by the new fulfilment code.

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("orders", "0007_checkoutpayment_saved_payment_method"),
    ]

    operations = [
        migrations.AddField(
            model_name="checkoutpayment",
            name="sim_status",
            field=models.CharField(
                blank=True,
                choices=[
                    ("", "Not applicable"),
                    ("pending", "Pending"),
                    ("processing", "Processing"),
                    ("done", "Done"),
                    ("failed", "Failed"),
                    ("needs_review", "Needs review"),
                    ("manual", "Handled manually"),
                ],
                db_index=True,
                default="",
                max_length=16,
            ),
        ),
        migrations.AddField(
            model_name="checkoutpayment",
            name="sim_attempts",
            field=models.PositiveSmallIntegerField(default=0),
        ),
        migrations.AddField(
            model_name="checkoutpayment",
            name="sim_attempted_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="checkoutpayment",
            name="sim_last_error",
            field=models.TextField(blank=True, default=""),
        ),
    ]
