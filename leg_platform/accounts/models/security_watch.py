"""The watch over published vulnerabilities of the installed packages (D-145). One row, application database.

The row holds the one option of the administration (lock automatically when an exploited vulnerability has no update;
default off = mail only, owner decision 2026-12-20) and the bookkeeping of the hourly check: times of the last attempt
and success, the start of a failure streak, the category each advisory was mailed with (once per advisory and
category), the findings of the last successful check for the page, and the notices waiting for the mail. A notice holds
package names, versions, advisory IDs and scores only: no personal data.
"""

from django.db import models
from django.utils.translation import gettext_lazy as _


class SecurityWatch(models.Model):
    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    lock_when_exploited = models.BooleanField(
        default=False,
        verbose_name=_("Lock the portal automatically"),
        help_text=_(
            "When on: if a severe vulnerability is known to be exploited (list of the US agency CISA) and no update "
            "can be installed automatically, the portal is locked for everyone until it is unlocked on the server. "
            "When off: you receive an email only."
        ),
    )
    state = models.JSONField(default=dict, blank=True, editable=False)

    class Meta:
        default_permissions = ()
        verbose_name = _("Security updates")
        verbose_name_plural = _("Security updates")

    @classmethod
    def load(cls):
        return cls.objects.get_or_create(pk=1)[0]
