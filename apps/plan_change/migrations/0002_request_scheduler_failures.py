from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("plan_change", "0001_initial"),
    ]

    operations = [
        migrations.AddField(
            model_name="planchangerequest",
            name="scheduler_failures",
            field=models.PositiveSmallIntegerField(default=0),
        ),
    ]
