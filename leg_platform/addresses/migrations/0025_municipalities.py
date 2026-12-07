import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    # Additive for the addresses: a new table, a new empty column with its index, and the municipality column of the
    # (small) station table. Applied to the existing file, the addresses are kept (see setup.prepare_directory). The
    # published generation has no municipalities then; the next import run loads the file again (importer._is_published).
    in_place = True

    dependencies = [
        ('addresses', '0024_address_generation_egid_index'),
    ]

    operations = [
        migrations.CreateModel(
            name='Municipality',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('generation', models.UUIDField(editable=False)),
                ('name', models.CharField(max_length=100)),
                ('canton', models.CharField(max_length=2)),
            ],
            options={
                'default_permissions': (),
                'constraints': [
                    models.UniqueConstraint(fields=('generation', 'canton', 'name'), name='municipality_canton_name'),
                ],
            },
        ),
        migrations.AddField(
            model_name='address',
            name='municipality',
            field=models.ForeignKey(
                db_constraint=False, db_index=False, editable=False, null=True,
                on_delete=django.db.models.deletion.DO_NOTHING, related_name='+', to='addresses.municipality',
            ),
        ),
        migrations.AddIndex(
            model_name='address',
            index=models.Index(fields=['municipality'], name='addr_municipality'),
        ),
        # The stations: the municipality instead of the postal code. The rows of earlier scans keep an empty
        # municipality; the next complete scan removes them (transformers.store).
        migrations.RemoveField(
            model_name='transformerstation',
            name='postal_code',
        ),
        migrations.AddField(
            model_name='transformerstation',
            name='municipality',
            field=models.CharField(blank=True, db_index=True, default='', editable=False, max_length=100),
        ),
    ]
