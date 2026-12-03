from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("sim_change", "0004_lock_plan_change_operation"),
    ]

    operations = [
        migrations.AddField(
            model_name="lineoperationlock",
            name="stale_alerted_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
