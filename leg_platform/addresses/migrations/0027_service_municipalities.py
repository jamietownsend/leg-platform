from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('addresses', '0026_clear_service_postal_codes'),
    ]

    operations = [
        # The model is renamed, not replaced, so that its content type and with it the right
        # ``addresses.manage_service_areas`` and its holders stay.
        migrations.RenameModel(old_name='ServicePostalCode', new_name='ServiceMunicipality'),
        migrations.RemoveField(model_name='servicemunicipality', name='postal_code'),
        migrations.AddField(
            model_name='servicemunicipality',
            name='name',
            field=models.CharField(default='', max_length=100, unique=True, verbose_name='Municipality'),
            preserve_default=False,
        ),
        migrations.AddField(
            model_name='servicemunicipality',
            name='canton',
            field=models.CharField(default='', max_length=2, verbose_name='Canton'),
            preserve_default=False,
        ),
        migrations.AlterModelOptions(
            name='servicemunicipality',
            options={
                'default_permissions': (),
                'ordering': ['name'],
                'permissions': [('manage_service_areas', 'Can manage the municipalities of the service area')],
                'verbose_name': 'Municipality of the service area',
                'verbose_name_plural': 'Municipalities of the service area',
            },
        ),
        migrations.RenameField(
            model_name='importrequest',
            old_name='last_transformer_postal_codes',
            new_name='last_transformer_municipalities',
        ),
    ]
