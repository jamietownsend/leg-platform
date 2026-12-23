from django.db import migrations, models


class Migration(migrations.Migration):
    # The queue lives in MariaDB, not in the directory file: setup does not rebuild the directory for it (D-153).

    dependencies = [
        ("addresses", "0029_drop_unused_address_indexes"),
    ]

    operations = [
        migrations.AddField(
            model_name="importqueueentry",
            name="is_automatic",
            field=models.BooleanField(default=False, editable=False),
        ),
    ]
