"""Address directory (own SQLite file, alias ``addresses``, public data) and the import queue row (application database); see ``router`` (D-075)."""

import uuid
from datetime import time, timedelta

from django.db import models
from django.db.models import Avg
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from leg_platform.accounts.models.common import EXACT_COLLATION

from .keys import key
from .storage import DIRECTORY_ALIAS  # noqa: F401  (the alias of the directory file, D-075)

# Default time of day of the daily address directory run (``schedule.import_run_time``).
DEFAULT_RUN_TIME = time(3, 0)


class Directory(models.Model):
    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    generation = models.UUIDField(default=uuid.uuid4, editable=False)
    data_date = models.DateField(null=True, verbose_name=_("Data date"))
    imported_at = models.DateTimeField(null=True, verbose_name=_("Imported at"))
    checksum = models.CharField(max_length=64, blank=True)
    # The day (instance time zone) on which the published file last changed, that is its checksum differed from the one
    # before (D-117, hint "stale"). Kept when the same file is downloaded again; null before the first publication.
    content_changed_at = models.DateField(null=True, editable=False)
    row_count = models.PositiveIntegerField(default=0, verbose_name=_("Address count"))
    # Whether the published generation carries the building identifier (EGID, D-049). A generation published
    # before that was added has none: it is replaced by the next import even if the checksum is unchanged.
    has_egid = models.BooleanField(default=False, editable=False)
    # The cantons the published generation keeps (``settings.ADDRESS_DIRECTORY_CANTONS`` at its import, D-075 amendment
    # 2026-12-07): sorted codes separated by commas, "" = all of Switzerland. Another value than the setting imports again.
    cantons = models.CharField(max_length=80, blank=True, default="", editable=False)
    # Import lease against concurrent imports (importer.py).
    import_token = models.UUIDField(null=True, editable=False)
    import_lease_until = models.DateTimeField(null=True, editable=False)

    class Meta:
        default_permissions = ()
        verbose_name = _("Address directory")
        verbose_name_plural = _("Address directory")

    @property
    def is_stale(self):
        return self.data_date is None or self.data_date < timezone.localdate() - timedelta(days=92)


class AddressQuerySet(models.QuerySet):
    def bulk_create(self, objs, *args, **kwargs):
        objs = list(objs)
        for address in objs:
            address.fill_keys()
        created = super().bulk_create(objs, *args, **kwargs)
        # The lookup tables of the same generation are filled in the same call (the importer inserts in chunks, each in
        # one transaction, and the generation is invisible until it is published: the tables switch with it).
        fill_lookup_tables(objs, using=self.db)
        return created


class Municipality(models.Model):
    """One political municipality of a generation (about 2,100 rows; columns COM_NAME and COM_CANTON of the official
    file, D-049 amendment of 2026-12-02). An address names its municipality by the key of this row, so the name is
    stored once. The area of the transformer station scan is chosen from these rows (D-118)."""

    generation = models.UUIDField(editable=False)
    name = models.CharField(max_length=100)
    canton = models.CharField(max_length=2)

    class Meta:
        default_permissions = ()
        constraints = [
            # Also the index of the picker: the municipalities of a canton, by name.
            models.UniqueConstraint(fields=["generation", "canton", "name"], name="municipality_canton_name"),
        ]


class Address(models.Model):
    generation = models.UUIDField(editable=False)
    street = models.CharField(max_length=255)
    house_number = models.CharField(max_length=32, blank=True)
    postal_code = models.CharField(max_length=4)
    locality = models.CharField(max_length=255)
    # Folded search copies (``keys``), filled on save and in bulk_create.
    street_key = models.CharField(max_length=255, editable=False, default="")
    house_number_key = models.CharField(max_length=32, editable=False, default="", blank=True)
    locality_key = models.CharField(max_length=255, editable=False, default="")
    # Federal building identifier (column BDG_EGID of the official file; D-049). One row per row of the file:
    # an address with several buildings (entrances) has several rows, a building with several addresses
    # shares its EGID over several rows. Null: the file gives the address no building.
    egid = models.PositiveIntegerField(null=True, editable=False)
    # Entrance of the building (column ADR_EDID, "Eingangsidentifikator"; D-049): with the EGID it tells the
    # entrances of one building (or the buildings of one address) apart. Null: the file gives none.
    entrance_id = models.PositiveSmallIntegerField(null=True, editable=False)
    # LV95 (EPSG:2056) position of the address point (columns ADR_EASTING and ADR_NORTHING; D-049 amendment of
    # 2026-10-25). Null: the file gives none. Used for the transformer station match (D-118).
    easting = models.DecimalField(max_digits=10, decimal_places=3, null=True, editable=False)
    northing = models.DecimalField(max_digits=10, decimal_places=3, null=True, editable=False)
    # The political municipality (``Municipality`` of the same generation). Null: a generation imported before the
    # municipalities were kept, or a row of the file without one. No database constraint: the rows of a generation are
    # inserted and deleted in bulk, and the municipality rows are deleted with their generation.
    municipality = models.ForeignKey(
        Municipality, null=True, on_delete=models.DO_NOTHING, db_constraint=False, db_index=False, related_name="+",
        editable=False,
    )

    objects = AddressQuerySet.as_manager()

    class Meta:
        default_permissions = ()
        indexes = [
            # Every lookup of addresses goes through it (D-149): the check of a complete address, the addresses of one
            # house number in all places, the suggestions (prefix range on the street key, in its order), the addresses
            # of the streets that ``AddressStreet`` found, the rows of one street. Covering, so that no table row is
            # read and the rows of one street and number are adjacent pages. The towns and the streets of a postal
            # code or town come from ``AddressPlace`` and ``AddressStreet``, never from an index of the addresses.
            models.Index(
                fields=[
                    "generation", "street_key", "house_number_key", "postal_code", "locality_key", "street",
                    "house_number", "locality",
                ],
                name="addr_house",
            ),
            # Is a building (EGID) in the current generation: the transformer station of a location (D-118).
            models.Index(fields=["generation", "egid"], name="addr_generation_egid"),
            # The addresses of a municipality: the buildings of the transformer station scan (D-118). The key of a
            # municipality belongs to one generation, so the generation is not part of the index.
            models.Index(fields=["municipality"], name="addr_municipality"),
        ]

    def fill_keys(self):
        self.street_key = key(self.street)
        self.house_number_key = key(self.house_number)
        self.locality_key = key(self.locality)

    def save(self, *args, **kwargs):
        self.fill_keys()
        super().save(*args, **kwargs)
        fill_lookup_tables([self], using=kwargs.get("using") or self._state.db)


class AddressPlace(models.Model):
    """One row per postal code and town of a generation (about 4,000): postal code to towns and town to postal codes
    without a scan of the addresses. Filled with the addresses (``fill_lookup_tables``)."""

    generation = models.UUIDField(editable=False)
    postal_code = models.CharField(max_length=4)
    locality = models.CharField(max_length=255)
    locality_key = models.CharField(max_length=255)
    # LV95 position of the place: the mean of all its addresses with coordinates (``fill_place_centres``). The fixes
    # of the address check rank places by their distance (km), a postal code far away is no near offer. Null: the file
    # has none.
    easting = models.FloatField(null=True, editable=False)
    northing = models.FloatField(null=True, editable=False)

    class Meta:
        default_permissions = ()
        constraints = [
            # Also the covering index "towns of a postal code".
            models.UniqueConstraint(
                fields=["generation", "postal_code", "locality_key", "locality"], name="place_postal_town",
            ),
        ]
        indexes = [
            # Postal codes of a town, prefix range on the town key.
            models.Index(fields=["generation", "locality_key", "postal_code"], name="place_town"),
        ]


class AddressStreet(models.Model):
    """One row per street, postal code and town of a generation (about 200,000, a thousandth of the addresses'
    bytes): the places of a street, the streets of a postal code or a town and the streets that start alike are index
    ranges of a small table instead of DISTINCT scans over millions of addresses."""

    generation = models.UUIDField(editable=False)
    street = models.CharField(max_length=255)
    street_key = models.CharField(max_length=255)
    postal_code = models.CharField(max_length=4)
    locality = models.CharField(max_length=255)
    locality_key = models.CharField(max_length=255)

    class Meta:
        default_permissions = ()
        constraints = [
            # Also the covering index "places of a street" and "streets that start alike".
            models.UniqueConstraint(
                fields=["generation", "street_key", "street", "postal_code", "locality"], name="street_place",
            ),
        ]
        indexes = [
            models.Index(fields=["generation", "postal_code", "street_key", "street"], name="street_postal"),
            models.Index(fields=["generation", "locality_key", "street_key", "street"], name="street_town"),
        ]


def fill_place_centres(generation, *, using=None, on_place=None):
    """Set the centre of every place of ``generation``: the mean of the coordinates of all its addresses (one grouped
    pass over the generation; an address without coordinates does not count, a place without any keeps none).

    One pass instead of one indexed query per place: no index of the addresses starts with the postal code or the town
    (D-149). ``on_place(done, total)`` (the import's progress, D-132 amendment 2026-12-19) is called after every
    place."""
    means = {
        (row["postal_code"], row["locality_key"]): (row["east"], row["north"])
        for row in Address.objects.using(using).filter(generation=generation, easting__isnull=False,
                                                       northing__isnull=False)
        .order_by().values("postal_code", "locality_key").annotate(east=Avg("easting"), north=Avg("northing"))
    }
    places = list(AddressPlace.objects.using(using).filter(generation=generation))
    for done, place in enumerate(places, start=1):
        mean = means.get((place.postal_code, place.locality_key))
        if mean is not None:
            place.easting, place.northing = float(mean[0]), float(mean[1])
        if on_place is not None:
            on_place(done, len(places))
    AddressPlace.objects.using(using).bulk_update(places, ["easting", "northing"], batch_size=500)


def fill_lookup_tables(addresses, *, using=None):
    """Make sure the place and street rows of these addresses exist (idempotent: a unique row is inserted once).

    EVERY write of addresses outside the importer (``bulk_create`` and ``save`` call this; ``update``, raw SQL and
    ``delete`` do not) must keep the tables in step: the lookups read ``AddressPlace`` and ``AddressStreet``, not the
    addresses. The importer publishes a generation only when both tables have rows for it
    (``importer._is_published``)."""
    places, streets = {}, {}
    for address in addresses:
        places[(address.generation, address.postal_code, address.locality_key, address.locality)] = None
        streets[(address.generation, address.street_key, address.street, address.postal_code, address.locality)] = (
            address.locality_key
        )
    if not places:
        return
    AddressPlace.objects.using(using).bulk_create(
        [AddressPlace(generation=g, postal_code=p, locality_key=k, locality=n) for (g, p, k, n) in places],
        ignore_conflicts=True, batch_size=500,
    )
    AddressStreet.objects.using(using).bulk_create(
        [
            AddressStreet(generation=g, street_key=k, street=s, postal_code=p, locality=n, locality_key=locality_key)
            for (g, k, s, p, n), locality_key in streets.items()
        ],
        ignore_conflicts=True, batch_size=500,
    )


class ImportRequest(models.Model):
    class State(models.TextChoices):
        IDLE = "idle", _("No import requested")
        QUEUED = "queued", _("Queued")
        RUNNING = "running", _("Running")
        SUCCEEDED = "succeeded", _("Completed")
        FAILED = "failed", _("Failed")

    class Source(models.TextChoices):
        ADDRESS = "address", _("Address directory")
        PLANT = "plant", _("Plant register")
        TRANSFORMER = "transformer", _("Transformer stations")

    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    state = models.CharField(max_length=12, choices=State, default=State.IDLE, verbose_name=_("Status"))
    # The import that holds this one claim (D-117): the address directory or the plant register. Both share the claim
    # (D-090): no import starts while the other one runs.
    source = models.CharField(max_length=12, choices=Source, default=Source.ADDRESS, editable=False)
    requested_at = models.DateTimeField(null=True, verbose_name=_("Requested at"))
    started_at = models.DateTimeField(null=True, verbose_name=_("Started at"))
    finished_at = models.DateTimeField(null=True, verbose_name=_("Finished at"))
    last_automatic_attempt_at = models.DateTimeField(
        null=True, verbose_name=_("Last automatic attempt at"),
    )
    is_automatic = models.BooleanField(default=False, editable=False)
    # Last manual repair that ended without an intact directory; the next one waits (importer.
    # REPAIR_RETRY_INTERVAL, D-076). Kept here because the directory file is what is damaged.
    last_failed_repair_at = models.DateTimeField(null=True, editable=False)
    # Progress of the running import (D-090): the runner's heartbeat writes these every few seconds. A
    # RUNNING job whose heartbeat is old belongs to a process that is gone (restart, kill) and is taken over.
    claim_token = models.UUIDField(null=True, editable=False)
    heartbeat_at = models.DateTimeField(null=True, editable=False)
    # The last time the import worker looked at the queue (D-133): the data imports page says when none is running.
    worker_seen_at = models.DateTimeField(null=True, editable=False)
    # A downloaded address archive that did not match its published checksum (D-154): the first and the last such
    # failure of a run of them. The first hours are retried every hour without the alarm (a CDN that still serves the
    # previous file); a mismatch that lasts gives the failure, the import log entry and the security event as before.
    checksum_mismatch_since = models.DateTimeField(null=True, editable=False)
    checksum_mismatch_at = models.DateTimeField(null=True, editable=False)
    # One of ``progress.PHASES`` while running; "unchanged" after a success without a download.
    phase = models.CharField(max_length=16, blank=True, default="", editable=False)
    bytes_done = models.PositiveBigIntegerField(null=True, editable=False)
    bytes_total = models.PositiveBigIntegerField(null=True, editable=False)
    rows_done = models.PositiveIntegerField(null=True, editable=False)
    # The time of the last progress of the running job (D-121): the status page shows how long ago it was.
    progress_at = models.DateTimeField(null=True, editable=False)
    # Consecutive runs of the address directory that found the file unchanged (D-122).
    unchanged_runs = models.PositiveIntegerField(default=0, editable=False)
    # The rows of the CSV of the running job (None: unknown) and ``progress.Progress.units``: the building counts per
    # municipality (D-122), the start of the phase and the measure of the phase (D-132 amendment 2026-12-19).
    rows_total = models.PositiveIntegerField(null=True, editable=False)
    progress_units = models.JSONField(null=True, editable=False)
    # The safe, fixed text of the last failure (``importer.ImportFailure``); never upstream data.
    last_error = models.CharField(max_length=255, blank=True, default="", editable=False)
    # The update flag (KONZEPT 3a, D-066): set once when a building could not be found in the directory nor at
    # swisstopo; the daily run (``schedule``) downloads the directory and a successful import that started
    # after the flag was set clears it. Never holds an address.
    update_flag_set_at = models.DateTimeField(null=True, editable=False)
    # When the last import ended because the official file lacks a required column ("Missing EGID column.",
    # "Missing entrance column."): the daily run then waits a week before it downloads again (schedule); cleared by a
    # successful import. The button is not held back.
    columns_missing_at = models.DateTimeField(null=True, editable=False)
    # The daily run (``schedule``): time of day (instance time zone) from which it may start the import, and the
    # day of the last run (at most one download per day). Read through ``schedule.import_run_time``.
    run_time = models.TimeField(default=DEFAULT_RUN_TIME, editable=False)
    last_scheduled_run_on = models.DateField(null=True, editable=False)
    # The day of the last daily run of the plant register (``schedule.run_plant_daily``, D-117); its own day, so that
    # the address run and the plant run do not use up each other's day.
    last_plant_scheduled_run_on = models.DateField(null=True, editable=False)
    # The result of the last plant run (D-117, administration block "PV-Anlagen (BFE)"): kept apart from the fields above,
    # which the address import overwrites. Set by ``jobs`` when a plant run ends: ``State.SUCCEEDED`` or ``State.FAILED``,
    # the time, and the fixed failure text ("" after a success).
    last_plant_state = models.CharField(max_length=12, blank=True, default="", editable=False)
    last_plant_finished_at = models.DateTimeField(null=True, editable=False)
    last_plant_error = models.CharField(max_length=255, blank=True, default="", editable=False)
    # The weekly transformer station scan (D-118, ``schedule.run_transformer_weekly``): the day of its last run, the
    # result of the last run (``last_transformer_state``, time, fixed failure text) and the statistic of the last success.
    last_transformer_scheduled_run_on = models.DateField(null=True, editable=False)
    last_transformer_state = models.CharField(max_length=12, blank=True, default="", editable=False)
    last_transformer_finished_at = models.DateTimeField(null=True, editable=False)
    last_transformer_error = models.CharField(max_length=255, blank=True, default="", editable=False)
    last_transformer_municipalities = models.CharField(max_length=255, blank=True, default="", editable=False)
    last_transformer_buildings = models.PositiveIntegerField(null=True, editable=False)
    last_transformer_with_name = models.PositiveIntegerField(null=True, editable=False)
    # The result of the last address directory run (D-132): like ``last_plant_*``, so that the page shows one row per
    # source whichever source ran last (the shared fields above hold the job that ran last).
    last_address_state = models.CharField(max_length=12, blank=True, default="", editable=False)
    last_address_finished_at = models.DateTimeField(null=True, editable=False)
    last_address_error = models.CharField(max_length=255, blank=True, default="", editable=False)
    # In-progress figures of the running job (D-132): the data date and the rejected and skipped rows, copied by the
    # runner's heartbeat; cleared when a job is claimed.
    pending_data_date = models.DateField(null=True, editable=False)
    pending_rejected = models.PositiveIntegerField(null=True, editable=False)
    pending_skipped = models.PositiveIntegerField(null=True, editable=False)

    class Meta:
        default_permissions = ()
        permissions = [("request_directory_import", _("Can request an address directory import"))]
        verbose_name = _("Data import")
        verbose_name_plural = _("Data imports")

    def __str__(self):
        return str(_("Data import"))


class ImportQueueEntry(models.Model):
    """One waiting import (D-132): the durable queue of the data imports page. At most one entry per source; the order
    is the id. Holds no personal data; the actor is in the security event. Consumed by ``jobs.claim(queued=True)``."""

    source = models.CharField(max_length=12, choices=ImportRequest.Source, unique=True, editable=False)
    requested_at = models.DateTimeField(default=timezone.now, editable=False)
    # Put in by the daily run for the import worker (D-153): claimed as an automatic run (no repair, the attempt counts
    # for the regular refresh), like the run the daily run would have started itself.
    is_automatic = models.BooleanField(default=False, editable=False)

    class Meta:
        default_permissions = ()
        ordering = ["id"]


class PublishedFigures(models.Model):
    """Snapshot of the published figures of one source (D-132), in the application database. The status page reads this
    snapshot, so a directory file that is busy during an import never blanks the page. Written after a successful run
    (``jobs``); holds public data only."""

    source = models.CharField(max_length=12, choices=ImportRequest.Source, unique=True, editable=False)
    data_date = models.DateField(null=True, editable=False)
    imported_at = models.DateTimeField(null=True, editable=False)
    rows = models.PositiveIntegerField(default=0, editable=False)
    rejected = models.PositiveIntegerField(null=True, editable=False)
    skipped = models.PositiveIntegerField(null=True, editable=False)
    content_changed_at = models.DateField(null=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        default_permissions = ()


class ServiceMunicipality(models.Model):
    """A political municipality of the area the LEG serves; the transformer station scan covers the buildings of these
    municipalities (D-118, amendment of 2026-12-02).

    Instance data: chosen by staff in the administration (right ``addresses.manage_service_areas``) from the
    municipalities of the published address directory, never typed and never in code. The key is the name; the canton
    is kept for the list and the picker. Application database: an address import does not touch it.
    """

    name = models.CharField(max_length=100, unique=True, verbose_name=_("Municipality"))
    canton = models.CharField(max_length=2, verbose_name=_("Canton"))

    class Meta:
        default_permissions = ()
        ordering = ["name"]
        permissions = [("manage_service_areas", _("Can manage the municipalities of the service area"))]
        verbose_name = _("Municipality of the service area")
        verbose_name_plural = _("Municipalities of the service area")

    def __str__(self):
        return f"{self.name} ({self.canton})"


class TransformerStation(models.Model):
    """The transformer station of one building, from the public BKW high-discount map (D-118). In the address directory
    file (alias ``addresses``): one row per building (EGID), with no foreign key to the address generation. A weekly scan
    replaces the rows of the municipalities it scanned; a lookup joins them to the current generation by EGID.
    """

    class Match(models.TextChoices):
        EXACT = "exact", _("Exact")
        FALLBACK = "fallback", _("Nearest dot")
        NONE = "none", _("No dot")

    egid = models.PositiveIntegerField(unique=True, editable=False)
    # The name of the municipality of the building (``Municipality.name``). "": a row of a scan by postal codes (before
    # 2026-12-02); a scan replaces it when it covers the building, ``remove_transformer_stations`` otherwise.
    municipality = models.CharField(max_length=100, db_index=True, blank=True, default="", editable=False)
    # The cleaned name only (``transformers.CLEAN_NAME``), never the raw text of the map; "" when the map shows none.
    name = models.CharField(max_length=64, blank=True, default="", editable=False)
    match = models.CharField(max_length=8, choices=Match, editable=False)
    scanned_at = models.DateTimeField(editable=False)

    class Meta:
        default_permissions = ()
        verbose_name = _("Transformer station")
        verbose_name_plural = _("Transformer stations")


class BuildingLookup(models.Model):
    """The answer of the external building search for one address, kept so that it is not asked again (``buildings``).

    Lives in the application database, not in the directory file: an import does not replace it and the
    request threads may write it. The address itself is never stored, only a keyed digest of its normalised
    form; a found building is public data of the official directory. An empty list is a negative answer
    that expires after ``buildings.NEGATIVE_CACHE_DAYS``.
    """

    digest = models.CharField(max_length=64, unique=True, db_collation=EXACT_COLLATION, editable=False)
    # From when the answer is no longer used (``buildings.POSITIVE_CACHE_DAYS``, ``NEGATIVE_CACHE_DAYS``); the
    # scheduled cleanup deletes it then.
    expires_at = models.DateTimeField(db_index=True, editable=False)
    # [{"egid": 1, "street": "..", "house_number": "..", "postal_code": "..", "locality": ".."}, ...]
    buildings = models.JSONField(default=list, editable=False)

    class Meta:
        default_permissions = ()


class PlantRegister(models.Model):
    """The published generation of the plant register (BFE, D-117): one row, in the addresses file (alias ``addresses``)."""

    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    generation = models.UUIDField(default=uuid.uuid4, editable=False)
    data_date = models.DateField(null=True, editable=False)
    imported_at = models.DateTimeField(null=True, editable=False)
    # SHA-256 of the downloaded ZIP. Not compared with an official value (none is published; D-117).
    checksum = models.CharField(max_length=64, blank=True, editable=False)
    # The day on which the published file last changed (same rule as ``Directory.content_changed_at``, D-117).
    content_changed_at = models.DateField(null=True, editable=False)
    row_count = models.PositiveIntegerField(default=0, editable=False)
    rejected_count = models.PositiveIntegerField(default=0, editable=False)
    # Plants without an EGID: skipped, not stored (D-117).
    skipped_count = models.PositiveIntegerField(default=0, editable=False)
    # Statistic of the last successful import (D-117), not used for any decision and not shown yet. The address count
    # of the published directory when the plants were published, and the rows of the plant file (row_count plus
    # rejected_count plus skipped_count). A failed or refused import leaves all of these values as they were.
    address_count = models.PositiveIntegerField(default=0, editable=False)
    file_row_count = models.PositiveIntegerField(default=0, editable=False)

    class Meta:
        default_permissions = ()
        verbose_name = _("Plant register")
        verbose_name_plural = _("Plant register")


class Plant(models.Model):
    """One plant of the plant register (BFE, D-117): the fields the portal uses only, public register data.

    One building (EGID) can have several plants: the relation is one to many.
    """

    generation = models.UUIDField(editable=False)
    # Identifier of the source (column xtf_id), unique within a generation.
    xtf_id = models.CharField(max_length=64, editable=False)
    egid = models.PositiveIntegerField(editable=False)
    # Technology code of the source (column SubCategory, e.g. subcat_2 for photovoltaics).
    subcategory = models.CharField(max_length=16, editable=False)
    # Total power in kW (column TotalPower: first commissioning plus all extensions).
    total_power_kw = models.DecimalField(max_digits=11, decimal_places=3, editable=False)
    # LV95 (EPSG:2056) coordinates of the plant; null when the source gives none.
    x = models.DecimalField(max_digits=10, decimal_places=3, null=True, editable=False)
    y = models.DecimalField(max_digits=10, decimal_places=3, null=True, editable=False)

    class Meta:
        default_permissions = ()
        verbose_name = _("Plant of the register")
        verbose_name_plural = _("Plants of the register")
        constraints = [
            models.UniqueConstraint(fields=["generation", "xtf_id"], name="plant_generation_xtf_id"),
        ]
        indexes = [
            # Plants of one building.
            models.Index(fields=["generation", "egid"], name="plant_generation_egid"),
        ]


class HousekeepingStatus(models.Model):
    """The result of the housekeeping of both databases (D-119), one row (``pk=1``), application database.

    ``running_until`` is the lease of a run: while it is in the future no import starts (``jobs.claim``) and no
    second run starts. The per-step fields hold the last result of each step (state, time, fixed message code);
    the sizes are the table sizes before and after the MariaDB step, in bytes.
    """

    class State(models.TextChoices):
        SUCCEEDED = "succeeded", _("Completed")
        FAILED = "failed", _("Failed")
        SKIPPED = "skipped", _("Skipped")

    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    running_until = models.DateTimeField(null=True, editable=False)
    started_at = models.DateTimeField(null=True, verbose_name=_("Started at"))
    finished_at = models.DateTimeField(null=True, verbose_name=_("Finished at"))
    trigger = models.CharField(max_length=12, blank=True, verbose_name=_("Started by"))
    # The ISO week of the last run (manual or scheduled): the scheduled run runs once per week (D-119).
    last_run_week = models.CharField(max_length=8, blank=True, editable=False)
    sqlite_state = models.CharField(max_length=12, choices=State, blank=True, verbose_name=_("Address directory"))
    sqlite_finished_at = models.DateTimeField(null=True, verbose_name=_("Address directory finished at"))
    sqlite_message = models.CharField(max_length=40, blank=True, verbose_name=_("Address directory result"))
    sqlite_size_before = models.BigIntegerField(null=True, verbose_name=_("File size before (bytes)"))
    sqlite_size_after = models.BigIntegerField(null=True, verbose_name=_("File size after (bytes)"))
    mariadb_state = models.CharField(max_length=12, choices=State, blank=True, verbose_name=_("Application database"))
    mariadb_finished_at = models.DateTimeField(null=True, verbose_name=_("Application database finished at"))
    mariadb_message = models.CharField(max_length=40, blank=True, verbose_name=_("Application database result"))
    # {"table name": {"before": bytes, "after": bytes}} for the tables of the optimisation.
    mariadb_sizes = models.JSONField(default=dict, blank=True, verbose_name=_("Table sizes"))

    class Meta:
        default_permissions = ()
        permissions = [("run_housekeeping", _("Can run the housekeeping of the databases"))]
        verbose_name = _("Housekeeping")
        verbose_name_plural = _("Housekeeping")

    def __str__(self):
        return str(_("Housekeeping"))

    @classmethod
    def lease_active(cls, now):
        """True while a housekeeping run holds its lease (``jobs.claim`` refuses imports then)."""
        return cls.objects.filter(pk=1, running_until__gt=now).exists()


class HousekeepingError(models.Model):
    """One error of a housekeeping run (D-119), application database. Open until a successful run clears it.

    Holds fixed message codes and the name of the dump file only: never SQL, table content or dump content.
    """

    class Step(models.TextChoices):
        SQLITE = "sqlite", _("Address directory")
        MARIADB = "mariadb", _("Application database")
        DUMP = "dump", _("Dump")
        CLEANUP = "cleanup", _("Cleanup")

    occurred_at = models.DateTimeField(default=timezone.now, editable=False, verbose_name=_("Occurred at"))
    step = models.CharField(max_length=12, choices=Step, verbose_name=_("Step"))
    reason = models.CharField(max_length=40, verbose_name=_("Reason"))
    dump_file_name = models.CharField(max_length=255, blank=True, verbose_name=_("Dump file"))
    cleared_at = models.DateTimeField(null=True, blank=True, editable=False, verbose_name=_("Cleared at"))

    class Meta:
        default_permissions = ()
        ordering = ["-occurred_at", "-id"]
        verbose_name = _("Housekeeping error")
        verbose_name_plural = _("Housekeeping errors")


class ImportLogEntry(models.Model):
    """A failed import run of the address directory, the plant register or the transformer scan (D-121).

    Holds the source, the step, the fixed reason text of the importer and the time: never SQL, file content or personal
    data. Open until a later successful run of the same source clears it.
    """

    occurred_at = models.DateTimeField(default=timezone.now, editable=False, verbose_name=_("Occurred at"))
    source = models.CharField(max_length=12, choices=ImportRequest.Source, editable=False, verbose_name=_("Source"))
    step = models.CharField(max_length=20, blank=True, editable=False, verbose_name=_("Step"))
    reason = models.CharField(max_length=255, editable=False, verbose_name=_("Reason"))
    cleared_at = models.DateTimeField(null=True, blank=True, editable=False, verbose_name=_("Cleared at"))
    # The kind of the event: an error, the data is old (stale), or the downloaded file is unchanged (D-122).
    kind = models.CharField(max_length=10, default="error", editable=False, verbose_name=_("Kind"))
    count = models.PositiveIntegerField(null=True, blank=True, editable=False, verbose_name=_("Unchanged runs"))

    class Meta:
        default_permissions = ()
        ordering = ["-occurred_at", "-id"]
        verbose_name = _("Import error")
        verbose_name_plural = _("Import errors")
