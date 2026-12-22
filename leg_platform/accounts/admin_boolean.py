"""Yes/no values of the administration with a translated text (D-150).

Django prints a yes/no value as ``<img src=".../icon-yes.svg" alt="True">``: the alternative text, which a screen reader
reads, is the Python value, English and untranslated. The administration shows the value as a check mark or a quiet dash
that the stylesheet draws on this very image (``img[src$="/icon-yes.svg"]``), so the image stays and only its text changes:
"Yes", "No" or "Unknown" in the language of the request (Django's own msgids, which every catalogue of the portal has).

``_boolean_icon`` is a private function of Django's ``admin_list`` template tags, which the admin utilities and helpers
import when they need it (Django 6.0 and 6.1, read 2026-12-22). Replacing the module attribute therefore reaches every
place; a Django that renames the function stops the start-up loudly instead of silently printing "True" again.
"""

from django.contrib.admin.templatetags import admin_list
from django.core.exceptions import ImproperlyConfigured
from django.templatetags.static import static
from django.utils.html import format_html
from django.utils.translation import gettext

ICONS = {True: "yes", False: "no", None: "unknown"}


def translated_boolean_icon(value):
    """Django's ``_boolean_icon`` with the text "Yes", "No" or "Unknown" instead of "True", "False" or "None"."""
    texts = {True: gettext("Yes"), False: gettext("No"), None: gettext("Unknown")}
    return format_html('<img src="{}" alt="{}">', static(f"admin/img/icon-{ICONS[value]}.svg"), texts[value])


def install_translated_boolean_icon():
    if not callable(getattr(admin_list, "_boolean_icon", None)):
        raise ImproperlyConfigured(
            "django.contrib.admin.templatetags.admin_list._boolean_icon is gone: adapt leg_platform/accounts/admin_boolean.py."
        )
    admin_list._boolean_icon = translated_boolean_icon
