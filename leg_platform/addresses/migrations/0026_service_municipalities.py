from django.db import migrations, models


def clear_postal_code_setting(apps, schema_editor):
    """The postal codes of the service area cannot be turned into municipalities (a postal code covers parts of several
    municipalities): the rows are removed and an operator chooses the municipalities once (D-118 of 2026-12-02). The
    right keeps its codename and its holders; only its text changes. No role is created or changed."""
    if schema_editor.connection.alias != "default":
        return
    apps.get_model("addresses", "ServicePostalCode").objects.all().delete()
    apps.get_model("addresses", "ImportRequest").objects.update(last_transformer_postal_codes="")
    # The text of the right, in plain SQL: this migration does not depend on the migrations of the rights (the
    # directory file would record them too). A new instance has no such row yet and gets the new text.
    connection = schema_editor.connection
    tables = connection.introspection.table_names()
    if "auth_permission" in tables and "django_content_type" in tables:
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE auth_permission SET name = %s WHERE codename = %s AND content_type_id IN "
                "(SELECT id FROM django_content_type WHERE app_label = %s)",
                ["Can manage the municipalities of the service area", "manage_service_areas", "addresses"],
            )


class Migration(migrations.Migration):

    dependencies = [
        ('addresses', '0025_municipalities'),
    ]

    operations = [
        # Not reversible: the removed postal codes are not kept.
        migrations.RunPython(clear_postal_code_setting, migrations.RunPython.noop),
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
