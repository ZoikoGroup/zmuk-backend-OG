# Hand-written: adds the view_esim_credentials permission (CTO Directive
# 28 Nov 2026, R1). The unrelated id-field drift in this app is left out.

from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ("sims", "0009_sim_inventory_retired"),
    ]

    operations = [
        migrations.AlterModelOptions(
            name="sim",
            options={
                "ordering": ["provisioning_status", "-first_activation_date", "iccid"],
                "permissions": [
                    ("view_esim_credentials", "Can view eSIM installation credentials (QR / activation code)"),
                ],
                "verbose_name": "SIM",
                "verbose_name_plural": "SIMs",
            },
        ),
    ]
