from django.db import migrations, models


class Migration(migrations.Migration):
    # The job row lives in MariaDB, not in the directory file: setup does not rebuild the directory for it (D-154).

    dependencies = [
        ("addresses", "0030_queue_entry_is_automatic"),
    ]

    operations = [
        migrations.AddField(
            model_name="importrequest",
            name="checksum_mismatch_since",
            field=models.DateTimeField(editable=False, null=True),
        ),
        migrations.AddField(
            model_name="importrequest",
            name="checksum_mismatch_at",
            field=models.DateTimeField(editable=False, null=True),
        ),
    ]
