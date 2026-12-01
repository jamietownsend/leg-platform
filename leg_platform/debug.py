"""Exception reporter filter of LEG-Platform.

Django's ``SafeExceptionReporterFilter`` masks settings and ``request.META`` values whose names
match ``hidden_settings`` on debug pages and in error reports. Its default pattern does not
cover the former ``EMAIL_ALLOWED_RECIPIENTS`` (D-116, no longer read), which held personal email addresses on development
machines (docs/DECISIONS.md, D-028). This filter extends Django's own pattern with
``RECIPIENTS``, so that terms Django adds in later versions are kept. ``SMTP`` masks ``SMTP_DELIVERY`` (the SMTP
connection with its password, D-143).

https://docs.djangoproject.com/en/6.0/howto/error-reporting/
"""

import re

from django.views.debug import SafeExceptionReporterFilter

HIDDEN_SETTINGS_PATTERN = SafeExceptionReporterFilter.hidden_settings.pattern + "|RECIPIENTS|SMTP"


class ExceptionReporterFilter(SafeExceptionReporterFilter):
    hidden_settings = re.compile(HIDDEN_SETTINGS_PATTERN, flags=re.IGNORECASE)
