"""WSGI entry point of LEG-Platform.

https://docs.djangoproject.com/en/6.0/howto/deployment/wsgi/
"""

import os

from django.core.wsgi import get_wsgi_application

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "leg_platform.settings")

from leg_platform.vulnerabilities.gate import LockGate  # noqa: E402 - after the settings module is set

# Nothing to declare here: the address directory is read-only in every process that does not
# declare itself a writer (leg_platform.addresses.storage, D-075).
# The lock of the portal answers before Django (D-145).
application = LockGate(get_wsgi_application())
