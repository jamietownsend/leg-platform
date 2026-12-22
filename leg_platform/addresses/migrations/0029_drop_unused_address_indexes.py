from django.db import migrations


class Migration(migrations.Migration):
    # In place (see setup.prepare_directory): dropping an index keeps every address row. The lookups read the streets
    # and places from AddressStreet and AddressPlace and the addresses through addr_house (D-149). SQLite moves the
    # pages of a dropped index to the freelist: the file shrinks with the next VACUUM (housekeeping, D-119). Reversed,
    # the indexes are built again from the rows (disk and minutes, like an in-place migration that adds them).
    in_place = True

    dependencies = [
        ("addresses", "0028_directory_cantons"),
    ]

    operations = [
        migrations.RemoveIndex(model_name="address", name="addr_generation_postal_street"),
        migrations.RemoveIndex(model_name="address", name="addr_generation_street"),
        migrations.RemoveIndex(model_name="address", name="addr_generation_locality"),
    ]
