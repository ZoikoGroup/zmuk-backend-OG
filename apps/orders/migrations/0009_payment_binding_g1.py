# Hand-written: payment-to-order binding (CTO directive v1.3, U4/G1).
#
# Before deploying, check production for two orders sharing one PaymentIntent
# (the constraint below cannot be added while any exist, and any found are
# evidence for the incident):
#
#   SELECT stripe_payment_intent_id, COUNT(*) FROM orders_checkoutpayment
#   WHERE stripe_payment_intent_id <> '' GROUP BY 1 HAVING COUNT(*) > 1;

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("orders", "0008_checkoutpayment_sim_fulfilment"),
    ]

    operations = [
        migrations.CreateModel(
            name="StripeWebhookEvent",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("event_id", models.CharField(max_length=255, unique=True)),
                ("event_type", models.CharField(blank=True, default="", max_length=100)),
                ("order_ref", models.CharField(blank=True, db_index=True, default="", max_length=24)),
                ("received_at", models.DateTimeField(auto_now_add=True)),
            ],
            options={
                "verbose_name": "Stripe webhook event",
                "verbose_name_plural": "Stripe webhook events",
                "ordering": ["-received_at"],
            },
        ),
        migrations.AddField(
            model_name="checkoutpayment",
            name="payment_check_error",
            field=models.TextField(blank=True, default=""),
        ),
        migrations.AddField(
            model_name="checkoutpayment",
            name="payment_verified_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AlterField(
            model_name="checkoutpayment",
            name="sim_status",
            field=models.CharField(
                blank=True,
                choices=[
                    ("", "Not applicable"), ("pending", "Pending"), ("held", "Held (supplier switch off)"),
                    ("processing", "Processing"), ("done", "Done"), ("failed", "Failed"),
                    ("needs_review", "Needs review"), ("manual", "Handled manually"),
                ],
                db_index=True, default="", max_length=16,
            ),
        ),
        migrations.AddConstraint(
            model_name="checkoutpayment",
            constraint=models.UniqueConstraint(
                condition=models.Q(("stripe_payment_intent_id", ""), _negated=True),
                fields=("stripe_payment_intent_id",),
                name="orders_checkout_one_order_per_payment_intent",
            ),
        ),
    ]
