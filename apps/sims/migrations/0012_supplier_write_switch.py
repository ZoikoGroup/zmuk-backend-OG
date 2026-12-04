# Hand-written: central Transatel supplier-write switch (CTO directive v1.3,
# U4/G4). The unrelated id-field drift in this app is left out.
#
# The "purchase" switch is created OFF: after deploy, new SIM activations are
# held until a named person switches it on in admin with a reason.

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


def create_purchase_switch_off(apps, schema_editor):
    Switch = apps.get_model("sims", "SupplierWriteSwitch")
    Change = apps.get_model("sims", "SupplierWriteSwitchChange")
    switch, created = Switch.objects.get_or_create(
        journey="purchase",
        defaults={"enabled": False, "reason": "Created OFF at deploy (CTO directive v1.3, U4/G4)."},
    )
    if created:
        Change.objects.create(
            switch=switch, previous=False, enabled=False,
            reason="Created OFF at deploy (CTO directive v1.3, U4/G4).",
        )


class Migration(migrations.Migration):

    dependencies = [
        ("sims", "0011_alter_order_id_alter_sim_id_alter_simreservation_id"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="SupplierWriteSwitch",
            fields=[
                ("id", models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("journey", models.CharField(
                    choices=[("purchase", "Website purchases (new SIM activation)")], max_length=32, unique=True)),
                ("enabled", models.BooleanField(
                    default=False,
                    help_text="On: new SIM activations are sent to Transatel. Off: they are held, nothing is sent.",
                    verbose_name="On")),
                ("reason", models.TextField(blank=True, default="")),
                ("reference", models.CharField(blank=True, default="", max_length=100)),
                ("changed_at", models.DateTimeField(blank=True, null=True)),
                ("changed_by", models.ForeignKey(
                    blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL,
                    related_name="+", to=settings.AUTH_USER_MODEL)),
            ],
            options={
                "verbose_name": "Supplier write switch",
                "verbose_name_plural": "Supplier write switches",
            },
        ),
        migrations.CreateModel(
            name="SupplierWriteSwitchChange",
            fields=[
                ("id", models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("previous", models.BooleanField(verbose_name="Was on")),
                ("enabled", models.BooleanField(verbose_name="Now on")),
                ("reason", models.TextField()),
                ("reference", models.CharField(blank=True, default="", max_length=100)),
                ("changed_by_name", models.CharField(blank=True, default="", max_length=150)),
                ("changed_at", models.DateTimeField(auto_now_add=True)),
                ("changed_by", models.ForeignKey(
                    blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL,
                    related_name="+", to=settings.AUTH_USER_MODEL)),
                ("switch", models.ForeignKey(
                    on_delete=django.db.models.deletion.PROTECT, related_name="changes",
                    to="sims.supplierwriteswitch")),
            ],
            options={
                "verbose_name": "Supplier write switch change",
                "verbose_name_plural": "Supplier write switch changes",
                "ordering": ["-changed_at", "-pk"],
            },
        ),
        migrations.RunPython(create_purchase_switch_off, migrations.RunPython.noop),
    ]
