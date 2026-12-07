from django.db import migrations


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
    """Data only, apart from the schema change of 0027: MariaDB has no transactional DDL, so a migration that mixes both
    can stop half-way unrecorded. This one runs in one transaction and can run again."""

    dependencies = [
        ('addresses', '0025_municipalities'),
    ]

    operations = [
        # Not reversible: the removed postal codes are not kept.
        migrations.RunPython(clear_postal_code_setting, migrations.RunPython.noop),
    ]
