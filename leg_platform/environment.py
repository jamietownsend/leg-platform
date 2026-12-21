"""Validation of the environment configuration of an instance (D-027).

The settings module reads its configuration only from environment variables. This module
validates them in one place and refuses to start on missing or unsafe values; security settings
are relaxed only for ``APP_ENV=local``. The functions take the environment as a mapping, so
tests can call them with any values. Error messages never contain secret values.
"""

from __future__ import annotations

import ipaddress
import os
import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import SplitResult, urlsplit

from django.core.exceptions import ImproperlyConfigured

from leg_platform import instance_layout

APP_ENV_LOCAL = "local"
APP_ENV_STAGE = "stage"
APP_ENV_PRODUCTION = "production"
APP_ENVS = (APP_ENV_LOCAL, APP_ENV_STAGE, APP_ENV_PRODUCTION)

EMAIL_MODE_CONSOLE = "console"
EMAIL_MODE_GRAPH = "graph"
EMAIL_MODE_SMTP = "smtp"

# SMTP delivery (D-143): implicit TLS or STARTTLS, never plain text.
SMTP_SECURITY_SSL = "ssl"
SMTP_SECURITY_STARTTLS = "starttls"
SMTP_SECURITIES = (SMTP_SECURITY_SSL, SMTP_SECURITY_STARTTLS)
# The submission ports of RFC 8314 (section 3.3, implicit TLS) and RFC 6409 (section 3.1, STARTTLS).
SMTP_DEFAULT_PORTS = {SMTP_SECURITY_SSL: 465, SMTP_SECURITY_STARTTLS: 587}
# Read only with EMAIL_MODE=smtp; with any other mode a value refuses the start, so it is never ignored silently.
SMTP_VARIABLES = (
    "EMAIL_SMTP_HOST",
    "EMAIL_SMTP_PORT",
    "EMAIL_SMTP_SECURITY",
    "EMAIL_SMTP_USERNAME",
    "EMAIL_SMTP_PASSWORD",
)
# Where an operator sets the variables (docs/DEPLOYMENT.md, section 5; docs/STARTUP.md, sections 4 and 6).
# The file of the instance <instance> (D-147); the identifier is not known yet when APP_ENV is refused.
SERVER_ENVIRONMENT_FILE = "/etc/leg-platform/<instance>.env"
WITHHELD_VALUE_NOTE = "The value is not shown because it might contain a secret."

# One year, the value Django's documentation calls common for SECURE_HSTS_SECONDS.
DEFAULT_HSTS_SECONDS = 31536000

# The criteria of Django's deployment check security.W009, enforced outside APP_ENV=local.
SECRET_KEY_MIN_LENGTH = 50
SECRET_KEY_MIN_UNIQUE_CHARACTERS = 5
SECRET_KEY_INSECURE_PREFIX = "django-insecure-"

PORT_MIN = 1
PORT_MAX = 65535

# The instance of the host (D-147): its identifier names every host-level path (``instance_layout``). Required outside
# local; locally the placeholder "local" names server paths that do not exist on a development machine, so the lock
# of D-145 is neither set nor possible there (as before D-147).
INSTANCE_VARIABLE = "LEG_INSTANCE"
LOCAL_INSTANCE = "local"
# The local port of Gunicorn (the web unit binds 127.0.0.1:${LEG_WEB_PORT}); two instances on one host need two.
WEB_PORT_VARIABLE = "LEG_WEB_PORT"
LOCAL_WEB_PORT = 8000
WEB_PORT_MIN = 1024

# The address directory is an own SQLite file, not part of any backup (D-075). Outside local the
# default is below the systemd state directory of the instance; a configured value must be an absolute path
# outside the repository.
ADDRESS_DIRECTORY_FILE_VARIABLE = "ADDRESS_DIRECTORY_FILE"
ADDRESS_DIRECTORY_LOCAL_FOLDER = ".leg-platform-dev"
ADDRESS_DIRECTORY_FILE_NAME = "address-directory.sqlite3"
LOG_DIRECTORY_VARIABLE = "LOG_DIRECTORY"
REPOSITORY_ROOT = Path(__file__).resolve().parent.parent

# First-start variables of the initial system administrator (D-005, D-076). The password name
# contains "PASS", so Django's exception reporter filter masks it.
BOOTSTRAP_ADMIN_EMAIL_VARIABLE = "BOOTSTRAP_SYSTEM_ADMIN_EMAIL"
BOOTSTRAP_ADMIN_PASSWORD_VARIABLE = "BOOTSTRAP_SYSTEM_ADMIN_PASSWORD"

# Security log retention in days (D-018); the defaults are also the minimum.
SECURITY_LOG_RETENTION_DAYS = 30
SECURITY_LOG_LONG_RETENTION_DAYS = 365

# Neutral platform default; instance values belong to the configuration (D-013, D-014).
DEFAULT_INSTANCE_NAME = "LEG Platform"
INSTANCE_NAME_MAX_LENGTH = 100
# Used only with APP_ENV=local, where the development server listens on this origin.
LOCAL_INSTANCE_BASE_URL = "http://127.0.0.1:8000"

_TRUE_VALUES = ("true",)
_FALSE_VALUES = ("false",)

# Delivery modes per APP_ENV (D-028, D-070, D-116, D-143): local allows console output only, never real delivery,
# because the local database can hold stage data of real persons; stage and production allow Microsoft Graph or SMTP
# delivery, never the console, so security links never reach console or server logs, and stage behaves exactly like
# production.
ALLOWED_EMAIL_MODES = {
    APP_ENV_LOCAL: (EMAIL_MODE_CONSOLE,),
    APP_ENV_STAGE: (EMAIL_MODE_GRAPH, EMAIL_MODE_SMTP),
    APP_ENV_PRODUCTION: (EMAIL_MODE_GRAPH, EMAIL_MODE_SMTP),
}


@dataclass(frozen=True)
class SmtpDelivery:
    """The SMTP delivery (D-143). The password, the user name and the host never appear in repr()."""

    host: str
    port: int
    security: str
    username: str
    password: str

    @property
    def use_ssl(self) -> bool:
        return self.security == SMTP_SECURITY_SSL

    @property
    def use_tls(self) -> bool:
        return self.security == SMTP_SECURITY_STARTTLS

    def __repr__(self) -> str:
        return f"SmtpDelivery(security={self.security!r}, port={self.port!r})"


@dataclass(frozen=True)
class EnvironmentConfig:
    """Validated configuration read from the environment."""

    app_env: str
    debug: bool
    secret_key: str
    secret_key_fallbacks: tuple[str, ...]
    allowed_hosts: tuple[str, ...]
    csrf_trusted_origins: tuple[str, ...]
    secure_proxy_ssl_header: tuple[str, str] | None
    axes_ipware_proxy_count: int
    hsts_seconds: int
    hsts_include_subdomains: bool
    email_mode: str
    instance_base_url: str
    instance_name: str
    instance_privacy_url: str
    instance_website_url: str
    db_name: str
    db_user: str
    db_password: str
    db_host: str
    db_port: str
    security_log_retention_days: int
    security_log_long_retention_days: int
    # The instance identifier (D-147) and the local port of its Gunicorn.
    instance: str = LOCAL_INSTANCE
    web_port: int = LOCAL_WEB_PORT
    # The SQLite file of the address directory (D-075); a path, never a secret.
    address_directory_file: str = ""
    # The import in the web process starts by itself when due (D-090); False: only the worker or the button.
    address_import_automatic: bool = True
    # The cantons whose addresses the import keeps (D-075 amendment 2026-12-07), sorted; () = all of Switzerland.
    address_directory_cantons: tuple[str, ...] = ()
    # Folder of the application log files (D-092); "" = no file logging (standard error only, e.g. journald).
    log_directory: str = ""
    # The one server that collects the Swisseldex Datahub messages (D-139); never with APP_ENV=local.
    datahub_collection_allowed: bool = False
    # Only with EMAIL_MODE=smtp (D-143); None otherwise.
    email_smtp: SmtpDelivery | None = None

    @property
    def is_local(self) -> bool:
        return self.app_env == APP_ENV_LOCAL

    def __repr__(self) -> str:
        # Never expose secrets through repr(), e.g. in tracebacks or debug output.
        return f"EnvironmentConfig(app_env={self.app_env!r}, debug={self.debug!r})"


def _get(env: Mapping[str, str], name: str) -> str:
    return env.get(name, "").strip()


def _split_list(value: str) -> tuple[str, ...]:
    return tuple(item.strip() for item in value.split(",") if item.strip())


def _is_ascii_number(value: str) -> bool:
    # str.isdigit() also accepts characters such as "²" that int() rejects.
    return re.fullmatch(r"[0-9]+", value) is not None


def _parse_bool(env: Mapping[str, str], name: str, default: bool) -> bool:
    value = _get(env, name).lower()
    if not value:
        return default
    if value in _TRUE_VALUES:
        return True
    if value in _FALSE_VALUES:
        return False
    raise ImproperlyConfigured(f"{name} must be 'True' or 'False'.")


def parse_app_env(env: Mapping[str, str]) -> str:
    value = _get(env, "APP_ENV")
    if value not in APP_ENVS:
        # The value is not repeated (a malformed line could carry a secret into it); APP_ENV itself is unknown here,
        # so both places are named.
        raise ImproperlyConfigured(
            f"APP_ENV must be one of {', '.join(APP_ENVS)}. Set APP_ENV in the environment file "
            f"{SERVER_ENVIRONMENT_FILE} on a server (docs/DEPLOYMENT.md, section 5), or locally in the environment "
            f"variables of the process (user variables or the start block, docs/STARTUP.md, sections 4 and 6). "
            f"{WITHHELD_VALUE_NOTE}"
        )
    return value


def parse_debug(env: Mapping[str, str], app_env: str) -> bool:
    value = _get(env, "DJANGO_DEBUG").lower()
    if value in ("",) + _FALSE_VALUES:
        return False
    if value not in _TRUE_VALUES:
        raise ImproperlyConfigured("DJANGO_DEBUG must be 'True' or 'False'.")
    if app_env != APP_ENV_LOCAL:
        raise ImproperlyConfigured("DJANGO_DEBUG=True is only allowed with APP_ENV=local.")
    return True


def _check_secret_key_strength(name: str, value: str) -> None:
    if (
        len(value) < SECRET_KEY_MIN_LENGTH
        or len(set(value)) < SECRET_KEY_MIN_UNIQUE_CHARACTERS
        or value.startswith(SECRET_KEY_INSECURE_PREFIX)
    ):
        raise ImproperlyConfigured(
            f"{name} must be a random value with at least {SECRET_KEY_MIN_LENGTH} "
            f"characters and at least {SECRET_KEY_MIN_UNIQUE_CHARACTERS} unique characters, "
            f"not prefixed with {SECRET_KEY_INSECURE_PREFIX!r}."
        )


def parse_secret_keys(env: Mapping[str, str], app_env: str) -> tuple[str, tuple[str, ...]]:
    secret_key = _get(env, "DJANGO_SECRET_KEY")
    if not secret_key:
        raise ImproperlyConfigured("DJANGO_SECRET_KEY must be set.")
    fallbacks = _split_list(_get(env, "DJANGO_SECRET_KEY_FALLBACKS"))
    if app_env != APP_ENV_LOCAL:
        _check_secret_key_strength("DJANGO_SECRET_KEY", secret_key)
        for fallback in fallbacks:
            _check_secret_key_strength("Each value of DJANGO_SECRET_KEY_FALLBACKS", fallback)
    return secret_key, fallbacks


def parse_allowed_hosts(env: Mapping[str, str], app_env: str) -> tuple[str, ...]:
    hosts = _split_list(_get(env, "DJANGO_ALLOWED_HOSTS"))
    for host in hosts:
        # "*" allows every host; a leading dot all subdomains (D-025).
        if "*" in host or host.startswith("."):
            raise ImproperlyConfigured(
                f"DJANGO_ALLOWED_HOSTS must list exact host names; wildcards are not "
                f"allowed (got {host!r})."
            )
    if not hosts and app_env != APP_ENV_LOCAL:
        raise ImproperlyConfigured("DJANGO_ALLOWED_HOSTS must be set outside APP_ENV=local.")
    return hosts


def parse_csrf_trusted_origins(env: Mapping[str, str], app_env: str) -> tuple[str, ...]:
    origins = _split_list(_get(env, "DJANGO_CSRF_TRUSTED_ORIGINS"))
    allowed_schemes = ("https",) if app_env != APP_ENV_LOCAL else ("https", "http")
    for origin in origins:
        if "*" in origin:
            # Django accepts "https://*.example.com"; the project never trusts a wildcard.
            raise ImproperlyConfigured(
                f"DJANGO_CSRF_TRUSTED_ORIGINS must not contain wildcards (got {origin!r})."
            )
        parts = urlsplit(origin)
        try:
            # Accessing port raises ValueError for a non-numeric or out-of-range port.
            port = parts.port
        except ValueError:
            port = -1
        if (
            parts.scheme not in allowed_schemes
            or not parts.hostname
            or (port is not None and not PORT_MIN <= port <= PORT_MAX)
            or parts.path
            or parts.query
            or parts.fragment
            or parts.username
            or parts.password
        ):
            raise ImproperlyConfigured(
                f"Each value of DJANGO_CSRF_TRUSTED_ORIGINS must be an origin of the form "
                f"{' or '.join(s + '://host[:port]' for s in allowed_schemes)} "
                f"(got {origin!r})."
            )
    return origins


def parse_secure_proxy_ssl_header(env: Mapping[str, str]) -> tuple[str, str] | None:
    value = _get(env, "DJANGO_SECURE_PROXY_SSL_HEADER")
    if not value:
        return None
    name, separator, header_value = (part.strip() for part in value.partition(","))
    if not separator or not name.startswith("HTTP_") or not header_value or "," in header_value:
        raise ImproperlyConfigured(
            "DJANGO_SECURE_PROXY_SSL_HEADER must have the form 'HTTP_<HEADER>,<value>', "
            "e.g. 'HTTP_X_FORWARDED_PROTO,https'."
        )
    return name, header_value


def parse_axes_ipware_proxy_count(env: Mapping[str, str]) -> int:
    """Return the trusted proxy count; zero trusts no forwarded client-IP headers."""
    value = _get(env, "AXES_IPWARE_PROXY_COUNT")
    if not value:
        return 0
    if not _is_ascii_number(value):
        raise ImproperlyConfigured(
            "AXES_IPWARE_PROXY_COUNT must be a non-negative ASCII integer."
        )
    try:
        return int(value)
    except ValueError:
        raise ImproperlyConfigured(
            "AXES_IPWARE_PROXY_COUNT must be a non-negative ASCII integer."
        ) from None


def parse_hsts_seconds(env: Mapping[str, str]) -> int:
    value = _get(env, "DJANGO_SECURE_HSTS_SECONDS")
    if not value:
        return DEFAULT_HSTS_SECONDS
    if not _is_ascii_number(value) or int(value) < 1:
        raise ImproperlyConfigured("DJANGO_SECURE_HSTS_SECONDS must be a positive integer.")
    return int(value)


def parse_hsts_include_subdomains(env: Mapping[str, str]) -> bool:
    # Off by default: the policy would also apply to every host below the host name (D-028).
    return _parse_bool(env, "DJANGO_SECURE_HSTS_INCLUDE_SUBDOMAINS", default=False)


def parse_email(env: Mapping[str, str], app_env: str) -> str:
    mode = _get(env, "EMAIL_MODE")
    if not mode:
        # Only local development has a default; elsewhere the mode must be chosen explicitly.
        if app_env != APP_ENV_LOCAL:
            raise ImproperlyConfigured("EMAIL_MODE must be set outside APP_ENV=local.")
        mode = EMAIL_MODE_CONSOLE
    allowed = ALLOWED_EMAIL_MODES[app_env]
    if mode not in allowed:
        # The value is not repeated: a malformed line of the environment could carry a secret into it.
        raise ImproperlyConfigured(
            f"EMAIL_MODE has a value that is not allowed with APP_ENV={app_env}. Allowed: {', '.join(allowed)}. "
            f"{where_to_set('EMAIL_MODE', app_env)} {WITHHELD_VALUE_NOTE}"
        )
    return mode


def where_to_set(name: str, app_env: str) -> str:
    """The sentence of a start error that says where the operator corrects a variable."""
    if app_env == APP_ENV_LOCAL:
        return (
            f"Set {name} in the environment variables of the process (user variables or the start block, "
            f"docs/STARTUP.md, sections 4 and 6)."
        )
    return f"Set {name} in the environment file {SERVER_ENVIRONMENT_FILE} (docs/DEPLOYMENT.md, section 5)."


def is_valid_sender_address(value: str) -> bool:
    """Whether a value is one address in the strict sender pattern (D-116: the portal settings check it too)."""
    return bool(_SENDER_ADDRESS.fullmatch(value))


# Settings that moved into the portal settings or the E-Mail chapter of the administration (D-116). A value still
# in the environment is refused at start, so that it is never ignored silently.
MOVED_TO_ADMINISTRATION = (
    "EMAIL_SENDER_ADDRESS",
    "CONTACT_EMAIL_ADDRESS",
)

# Settings removed without a replacement (D-116: the recipient allowlist). A value is refused at start as well, so
# that nobody relies on a protection that no longer exists; the message must not point to the administration.
REMOVED_WITHOUT_REPLACEMENT = ("EMAIL_ALLOWED_RECIPIENTS",)


def refuse_moved_variables(env: Mapping[str, str]) -> None:
    for name in MOVED_TO_ADMINISTRATION:
        if _get(env, name):
            raise ImproperlyConfigured(
                f"{name} is no longer read from the environment (D-116): set it in the portal settings of the "
                f"administration and remove the variable."
            )
    for name in REMOVED_WITHOUT_REPLACEMENT:
        if _get(env, name):
            raise ImproperlyConfigured(
                f"{name} is no longer supported (D-116): the recipient allowlist was removed and has no "
                f"replacement. Remove the variable from the environment."
            )


def is_valid_instance_name(value: str) -> bool:
    """Whether a name of the instance may be used: at most INSTANCE_NAME_MAX_LENGTH characters
    and no control, format or line separator characters (it appears in email subjects, so
    control characters would allow header injection). Shared by the environment value and the
    portal settings (D-073)."""
    return len(value) <= INSTANCE_NAME_MAX_LENGTH and not any(
        unicodedata.category(character).startswith("C")
        or unicodedata.category(character) in ("Zl", "Zp")
        for character in value
    )


def parse_instance_name(env: Mapping[str, str]) -> str:
    value = _get(env, "INSTANCE_NAME") or DEFAULT_INSTANCE_NAME
    if not is_valid_instance_name(value):
        raise ImproperlyConfigured(
            f"INSTANCE_NAME must have at most {INSTANCE_NAME_MAX_LENGTH} characters and "
            "no control or line separator characters."
        )
    return value


def has_unsafe_url_character(value: str) -> bool:
    """Whether a text has a character that has no place in an address printed into a page or a
    header: white space, control and format characters (zero-width space, bidi override) and
    line or paragraph separators (Cc, Cf, Zl, Zp)."""
    return any(
        character.isspace() or unicodedata.category(character) in ("Cc", "Cf", "Zl", "Zp")
        for character in value
    )


def _parse_url(name: str, value: str, allowed_schemes: tuple[str, ...]) -> SplitResult:
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        # An unclosed bracket or a non-numeric port: a configuration error with a message.
        raise ImproperlyConfigured(f"{name} is not a valid URL.") from None
    if (
        parts.scheme not in allowed_schemes
        or not parts.hostname
        or has_unsafe_url_character(value)
        or (port is not None and not PORT_MIN <= port <= PORT_MAX)
        or parts.username
        or parts.password
        or parts.fragment
    ):
        raise ImproperlyConfigured(
            f"{name} must be an absolute {' or '.join(s + '://' for s in allowed_schemes)} URL "
            "without credentials or fragment."
        )
    return parts


def parse_instance_base_url(
    env: Mapping[str, str], app_env: str, allowed_hosts: tuple[str, ...]
) -> str:
    """Return the canonical origin of the instance, used to build links in emails and the passkey origin (D-013).

    The host must be one of ALLOWED_HOSTS, so the configuration cannot point links elsewhere.
    """
    value = _get(env, "INSTANCE_BASE_URL")
    if not value:
        if app_env != APP_ENV_LOCAL:
            raise ImproperlyConfigured("INSTANCE_BASE_URL must be set outside APP_ENV=local.")
        return LOCAL_INSTANCE_BASE_URL
    schemes = ("https",) if app_env != APP_ENV_LOCAL else ("https", "http")
    parts = _parse_url("INSTANCE_BASE_URL", value, schemes)
    if parts.path not in ("", "/") or parts.query:
        # The application runs on its own host name, never under a path (D-025).
        raise ImproperlyConfigured("INSTANCE_BASE_URL must be an origin without a path.")
    if allowed_hosts and parts.hostname.lower() not in (host.lower() for host in allowed_hosts):
        raise ImproperlyConfigured("The host of INSTANCE_BASE_URL must be in DJANGO_ALLOWED_HOSTS.")
    return f"{parts.scheme}://{parts.netloc}"


def parse_instance_link(env: Mapping[str, str], name: str, required: bool) -> str:
    """Return an absolute https:// URL of the instance configuration, or an empty string."""
    value = _get(env, name)
    if not value:
        if required:
            raise ImproperlyConfigured(f"{name} must be set outside APP_ENV=local.")
        return ""
    _parse_url(name, value, ("https",))
    return value


# The sender address is stricter than a recipient: ASCII letters, digits and a few safe
# characters in the local part, and a host name with at least two labels.
_SENDER_ADDRESS = re.compile(
    r"[A-Za-z0-9._%+-]+@[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)+"
)


# A host name of one or more labels (RFC 1123, section 2.1), optionally ending in a dot.
_HOST_NAME = re.compile(
    r"(?=[A-Za-z0-9.-]{1,253}\Z)[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*\.?"
)


def _is_host(value: str) -> bool:
    try:
        ipaddress.ip_address(value)
    except ValueError:
        return bool(_HOST_NAME.fullmatch(value))
    return True


def parse_smtp(env: Mapping[str, str], app_env: str, email_mode: str) -> SmtpDelivery | None:
    """Return the SMTP delivery for EMAIL_MODE=smtp, else None (D-143).

    The variables are read only in that mode; with another mode a value refuses the start. Error messages name the
    variable and where to set it, never its value.
    """
    if email_mode != EMAIL_MODE_SMTP:
        for name in SMTP_VARIABLES:
            if _get(env, name):
                raise ImproperlyConfigured(
                    f"{name} is read only with EMAIL_MODE=smtp (D-143). Remove it: {where_to_set(name, app_env)}"
                )
        return None
    values = {
        name: _get(env, name)
        for name in ("EMAIL_SMTP_HOST", "EMAIL_SMTP_SECURITY", "EMAIL_SMTP_USERNAME", "EMAIL_SMTP_PASSWORD")
    }
    missing = [name for name, value in values.items() if not value]
    if missing:
        raise ImproperlyConfigured(
            f"Missing SMTP settings for EMAIL_MODE=smtp: {', '.join(missing)}. {where_to_set(missing[0], app_env)}"
        )

    def invalid(name: str, rule: str) -> ImproperlyConfigured:
        return ImproperlyConfigured(f"{name} {rule}. {where_to_set(name, app_env)} {WITHHELD_VALUE_NOTE}")

    host = values["EMAIL_SMTP_HOST"]
    if not _is_host(host):
        raise invalid("EMAIL_SMTP_HOST", "must be a host name or an IP address")
    security = values["EMAIL_SMTP_SECURITY"].lower()
    if security not in SMTP_SECURITIES:
        # No plain-text option and no fallback: the connection is always encrypted.
        raise invalid("EMAIL_SMTP_SECURITY", f"must be one of {', '.join(SMTP_SECURITIES)}")
    port_value = _get(env, "EMAIL_SMTP_PORT")
    if not port_value:
        port = SMTP_DEFAULT_PORTS[security]
    elif _is_ascii_number(port_value) and PORT_MIN <= int(port_value) <= PORT_MAX:
        port = int(port_value)
    else:
        raise invalid("EMAIL_SMTP_PORT", f"must be a number from {PORT_MIN} to {PORT_MAX}")
    username = values["EMAIL_SMTP_USERNAME"]
    if has_unsafe_url_character(username):
        raise invalid("EMAIL_SMTP_USERNAME", "must not contain white space or control characters")
    if not username.isascii():
        # smtplib encodes the AUTH exchange as ASCII; a non-ASCII value would fail at the first send.
        raise invalid("EMAIL_SMTP_USERNAME", "must contain ASCII characters only")
    password = values["EMAIL_SMTP_PASSWORD"]
    if any(unicodedata.category(character) in ("Cc", "Zl", "Zp") for character in password):
        raise invalid("EMAIL_SMTP_PASSWORD", "must not contain control or line separator characters")
    if not password.isascii():
        raise invalid("EMAIL_SMTP_PASSWORD", "must contain ASCII characters only")
    return SmtpDelivery(
        host=host,
        port=port,
        security=security,
        username=username,
        password=values["EMAIL_SMTP_PASSWORD"],
    )


def parse_security_log_retention(env: Mapping[str, str]) -> tuple[int, int]:
    """Return the retention in days of the usual and of the long-kept entries (D-018)."""
    result = []
    for name, minimum in (
        ("SECURITY_LOG_RETENTION_DAYS", SECURITY_LOG_RETENTION_DAYS),
        ("SECURITY_LOG_LONG_RETENTION_DAYS", SECURITY_LOG_LONG_RETENTION_DAYS),
    ):
        value = _get(env, name)
        if not value:
            result.append(minimum)
            continue
        if not _is_ascii_number(value) or not minimum <= int(value) <= 36500:
            raise ImproperlyConfigured(f"{name} must be a number of days from {minimum} to 36500.")
        result.append(int(value))
    return result[0], result[1]


def parse_database(env: Mapping[str, str]) -> dict[str, str]:
    values = {name: _get(env, name) for name in ("DB_NAME", "DB_USER", "DB_PASSWORD")}
    missing = [name for name, value in values.items() if not value]
    if missing:
        raise ImproperlyConfigured(f"Missing database settings: {', '.join(missing)}.")
    port = _get(env, "DB_PORT") or "3306"
    if not _is_ascii_number(port) or not PORT_MIN <= int(port) <= PORT_MAX:
        raise ImproperlyConfigured(f"DB_PORT must be a number from {PORT_MIN} to {PORT_MAX}.")
    values["DB_HOST"] = _get(env, "DB_HOST") or "127.0.0.1"
    values["DB_PORT"] = port
    return values


@dataclass(frozen=True)
class BootstrapAdministrator:
    """The optional first-start variables of the initial system administrator (D-076)."""

    email: str
    password: str

    def __repr__(self) -> str:
        # Never expose the password through repr(), e.g. in tracebacks or debug output.
        return f"BootstrapAdministrator(email_set={bool(self.email)!r}, password_set={bool(self.password)!r})"


def parse_bootstrap_administrator(env: Mapping[str, str]) -> BootstrapAdministrator:
    """Read the optional first-start variables (D-005, D-076).

    Read only by ``manage.py setup_instance`` / ``setup_initial_administrator``, never loaded into
    Django's settings and not validated at start (the web process must keep starting when the
    password stays in the file). The password is used as given (only whitespace counts as not
    set); Django's password validators check it when the account is created.
    """
    password = env.get(BOOTSTRAP_ADMIN_PASSWORD_VARIABLE, "")
    return BootstrapAdministrator(
        email=_get(env, BOOTSTRAP_ADMIN_EMAIL_VARIABLE),
        password=password if password.strip() else "",
    )


def parse_address_directory_file(env: Mapping[str, str], app_env: str, instance: str = LOCAL_INSTANCE) -> str:
    """Return the path of the SQLite file of the address directory (D-075).

    A configured value must be an absolute path to a file outside the repository, without NUL or
    other control characters. Nothing is created here. The default is the state folder of the instance
    (``/var/lib/leg-platform-<instance>``, D-147) outside local and ``~/.leg-platform-dev`` locally. Error messages
    do not repeat the path.
    """
    raw = env.get(ADDRESS_DIRECTORY_FILE_VARIABLE, "")
    value = raw.strip()
    if not value:
        if app_env != APP_ENV_LOCAL:
            return instance_layout.layout(instance).address_directory_file.as_posix()
        try:
            home = Path.home()
        except RuntimeError:
            raise ImproperlyConfigured(
                "ADDRESS_DIRECTORY_FILE must be set: the home folder cannot be determined."
            ) from None
        return str(home / ADDRESS_DIRECTORY_LOCAL_FOLDER / ADDRESS_DIRECTORY_FILE_NAME)
    if any(unicodedata.category(character) in ("Cc", "Cf", "Zl", "Zp") for character in value):
        raise ImproperlyConfigured(
            "ADDRESS_DIRECTORY_FILE must not contain NUL or other control characters."
        )
    if not os.path.isabs(value):
        raise ImproperlyConfigured("ADDRESS_DIRECTORY_FILE must be an absolute path.")
    if value.endswith(("/", "\\")):
        raise ImproperlyConfigured("ADDRESS_DIRECTORY_FILE must name a file, not a folder.")
    try:
        resolved = Path(value).resolve()
    except (OSError, ValueError, RuntimeError):
        raise ImproperlyConfigured("ADDRESS_DIRECTORY_FILE is not a valid path.") from None
    if resolved == REPOSITORY_ROOT or REPOSITORY_ROOT in resolved.parents:
        raise ImproperlyConfigured("ADDRESS_DIRECTORY_FILE must point outside the repository.")
    if resolved.is_dir():
        raise ImproperlyConfigured("ADDRESS_DIRECTORY_FILE must name a file, not a folder.")
    return value


def parse_log_directory(env: Mapping[str, str], app_env: str, instance: str = LOCAL_INSTANCE) -> str:
    """Return the folder of the application log files, or "" for no file logging (D-092).

    Empty value: ``~/.leg-platform-dev/logs`` locally and ``/var/log/leg-platform-<instance>`` elsewhere (the
    systemd units name ``LogsDirectory=leg-platform-%i``, D-147). ``off`` turns file logging off (standard
    error only, e.g. journald). A configured value must be an absolute path to a folder outside the
    repository, without control characters; nothing is created here. Error messages do not repeat it.
    """
    value = env.get(LOG_DIRECTORY_VARIABLE, "").strip()
    if value.lower() == "off":
        return ""
    if not value:
        if app_env != APP_ENV_LOCAL:
            return instance_layout.layout(instance).logs_directory.as_posix()
        try:
            return str(Path.home() / ADDRESS_DIRECTORY_LOCAL_FOLDER / "logs")
        except RuntimeError:
            return ""
    if any(unicodedata.category(character) in ("Cc", "Cf", "Zl", "Zp") for character in value):
        raise ImproperlyConfigured("LOG_DIRECTORY must not contain NUL or other control characters.")
    if not os.path.isabs(value):
        raise ImproperlyConfigured("LOG_DIRECTORY must be an absolute path.")
    try:
        resolved = Path(value).resolve()
    except (OSError, ValueError, RuntimeError):
        raise ImproperlyConfigured("LOG_DIRECTORY is not a valid path.") from None
    if resolved == REPOSITORY_ROOT or REPOSITORY_ROOT in resolved.parents:
        raise ImproperlyConfigured("LOG_DIRECTORY must point outside the repository.")
    if resolved.is_file():
        raise ImproperlyConfigured("LOG_DIRECTORY must name a folder, not a file.")
    return value


# The 26 cantons as two-letter codes, the values of the column COM_CANTON of the official address file (D-049).
SWISS_CANTONS = frozenset({
    "AG", "AI", "AR", "BE", "BL", "BS", "FR", "GE", "GL", "GR", "JU", "LU", "NE",
    "NW", "OW", "SG", "SH", "SO", "SZ", "TG", "TI", "UR", "VD", "VS", "ZG", "ZH",
})


def parse_address_directory_cantons(env: Mapping[str, str]) -> tuple[str, ...]:
    """ADDRESS_DIRECTORY_CANTONS (default: all of Switzerland): a comma list of canton codes, e.g. "BE" (D-075 amendment
    2026-12-07). The import keeps only the addresses of these cantons (stage saves disk; production leaves it unset).
    An operational value like DATAHUB_COLLECTION_ALLOWED (D-070): stage and production may differ."""
    value = _get(env, "ADDRESS_DIRECTORY_CANTONS")
    if not value:
        return ()
    codes = [part.strip().upper() for part in value.split(",")]
    if any(code not in SWISS_CANTONS for code in codes):
        # The value is not repeated (a malformed line could carry a secret into it).
        raise ImproperlyConfigured(
            "ADDRESS_DIRECTORY_CANTONS must be a comma-separated list of two-letter Swiss canton codes, e.g. BE."
        )
    return tuple(sorted(set(codes)))


def parse_datahub_collection_allowed(env: Mapping[str, str], app_env: str) -> bool:
    """DATAHUB_COLLECTION_ALLOWED (default False): only the one server that collects sets it (D-139).

    The Datahub gives one access for the LEG and collected messages are deleted there, so two collecting servers
    would each miss messages. A development machine never collects.
    """
    allowed = _parse_bool(env, "DATAHUB_COLLECTION_ALLOWED", default=False)
    if allowed and app_env == APP_ENV_LOCAL:
        raise ImproperlyConfigured("DATAHUB_COLLECTION_ALLOWED=True is not allowed with APP_ENV=local.")
    return allowed


def parse_instance(env: Mapping[str, str], app_env: str) -> str:
    """LEG_INSTANCE: the identifier of the instance on its host (D-147), required outside local.

    Every host-level path of the application (lock files, maintenance page, dump status, address directory, logs)
    derives from it (``instance_layout``). Fails closed: a missing or invalid value refuses the start. When systemd
    names the state or log folder of the unit (``STATE_DIRECTORY``, ``LOGS_DIRECTORY``, set by ``StateDirectory=`` and
    ``LogsDirectory=`` of the template unit ``...@<instance>``), the folder of this identifier must be among them: an
    environment file of another instance refuses the start instead of reading that instance's lock.
    """
    value = _get(env, INSTANCE_VARIABLE)
    if not value:
        if app_env == APP_ENV_LOCAL:
            return LOCAL_INSTANCE
        raise ImproperlyConfigured(f"{INSTANCE_VARIABLE} must be set outside APP_ENV=local. "
                                   f"{where_to_set(INSTANCE_VARIABLE, app_env)}")
    try:
        layout = instance_layout.layout(value)
    except instance_layout.InstanceError:
        # The value is not repeated (a malformed line could carry a secret into it).
        raise ImproperlyConfigured(
            f"{INSTANCE_VARIABLE} must be a lowercase letter followed by at most eleven lowercase letters or digits, "
            f"and not a reserved name (docs/DEPLOYMENT.md, section 2.7). {WITHHELD_VALUE_NOTE}"
        ) from None
    for variable, folder in (("STATE_DIRECTORY", layout.state_directory), ("LOGS_DIRECTORY", layout.logs_directory)):
        given = env.get(variable, "")
        if given and folder.as_posix() not in given.split(":"):
            raise ImproperlyConfigured(
                f"{INSTANCE_VARIABLE} does not match the folder that systemd gave this unit ({variable}): "
                "the environment file belongs to another instance (docs/DEPLOYMENT.md, section 2.7)."
            )
    return value


def parse_web_port(env: Mapping[str, str], app_env: str) -> int:
    """LEG_WEB_PORT: the local port of Gunicorn (``127.0.0.1``), required outside local (D-147); the probe of the
    automatic update asks it (``probe_login_page``). 1024 to 65535; locally 8000 unless set."""
    value = _get(env, WEB_PORT_VARIABLE)
    if not value:
        if app_env == APP_ENV_LOCAL:
            return LOCAL_WEB_PORT
        raise ImproperlyConfigured(f"{WEB_PORT_VARIABLE} must be set outside APP_ENV=local. "
                                   f"{where_to_set(WEB_PORT_VARIABLE, app_env)}")
    if not _is_ascii_number(value) or not WEB_PORT_MIN <= int(value) <= PORT_MAX:
        raise ImproperlyConfigured(f"{WEB_PORT_VARIABLE} must be a number from {WEB_PORT_MIN} to {PORT_MAX}.")
    return int(value)


def load_environment(env: Mapping[str, str]) -> EnvironmentConfig:
    """Validate the environment and return the configuration; raise ImproperlyConfigured."""
    refuse_moved_variables(env)
    app_env = parse_app_env(env)
    debug = parse_debug(env, app_env)
    secret_key, secret_key_fallbacks = parse_secret_keys(env, app_env)
    email_mode = parse_email(env, app_env)
    email_smtp = parse_smtp(env, app_env, email_mode)
    database = parse_database(env)
    security_log_retention = parse_security_log_retention(env)
    allowed_hosts = parse_allowed_hosts(env, app_env)
    base_url = parse_instance_base_url(env, app_env, allowed_hosts)
    instance = parse_instance(env, app_env)
    return EnvironmentConfig(
        app_env=app_env,
        debug=debug,
        secret_key=secret_key,
        secret_key_fallbacks=secret_key_fallbacks,
        allowed_hosts=allowed_hosts,
        csrf_trusted_origins=parse_csrf_trusted_origins(env, app_env),
        secure_proxy_ssl_header=parse_secure_proxy_ssl_header(env),
        axes_ipware_proxy_count=parse_axes_ipware_proxy_count(env),
        hsts_seconds=parse_hsts_seconds(env),
        hsts_include_subdomains=parse_hsts_include_subdomains(env),
        email_mode=email_mode,
        instance_base_url=base_url,
        instance_name=parse_instance_name(env),
        # The privacy notice must be linked at registration (D-022), so it is required
        # wherever real persons register.
        instance_privacy_url=parse_instance_link(
            env, "INSTANCE_PRIVACY_URL", required=app_env != APP_ENV_LOCAL
        ),
        instance_website_url=parse_instance_link(env, "INSTANCE_WEBSITE_URL", required=False),
        db_name=database["DB_NAME"],
        db_user=database["DB_USER"],
        db_password=database["DB_PASSWORD"],
        db_host=database["DB_HOST"],
        db_port=database["DB_PORT"],
        security_log_retention_days=security_log_retention[0],
        security_log_long_retention_days=security_log_retention[1],
        instance=instance,
        web_port=parse_web_port(env, app_env),
        address_directory_file=parse_address_directory_file(env, app_env, instance),
        address_import_automatic=_parse_bool(env, "ADDRESS_IMPORT_AUTOMATIC", True),
        address_directory_cantons=parse_address_directory_cantons(env),
        log_directory=parse_log_directory(env, app_env, instance),
        datahub_collection_allowed=parse_datahub_collection_allowed(env, app_env),
        email_smtp=email_smtp,
    )


def security_settings(config: EnvironmentConfig) -> dict[str, object]:
    """Return the Django security settings that depend on APP_ENV.

    Outside APP_ENV=local, HTTPS-only settings apply. Locally, the development server
    serves plain HTTP, so cookies cannot be Secure and HTTPS is not enforced.
    """
    secure = not config.is_local
    settings: dict[str, object] = {
        "SESSION_COOKIE_SECURE": secure,
        "CSRF_COOKIE_SECURE": secure,
        "LANGUAGE_COOKIE_SECURE": secure,
        "SECURE_SSL_REDIRECT": secure,
        "SECURE_HSTS_SECONDS": config.hsts_seconds if secure else 0,
        # includeSubDomains would also cover every host below the application's host name; it
        # is a decision of the operator (DJANGO_SECURE_HSTS_INCLUDE_SUBDOMAINS). Preload is
        # never set: removal from browsers' preload lists is slow and not under the operator's
        # control (docs/DECISIONS.md, D-028).
        "SECURE_HSTS_INCLUDE_SUBDOMAINS": secure and config.hsts_include_subdomains,
        "SECURE_HSTS_PRELOAD": False,
        "SECURE_PROXY_SSL_HEADER": config.secure_proxy_ssl_header,
    }
    if secure:
        # Browsers accept "__Host-" cookies only if they are Secure, have Path=/ and no
        # Domain attribute (draft-ietf-httpbis-rfc6265bis; D-025).
        settings["SESSION_COOKIE_NAME"] = "__Host-sessionid"
        settings["CSRF_COOKIE_NAME"] = "__Host-csrftoken"
        settings["LANGUAGE_COOKIE_NAME"] = "__Host-language"
    else:
        settings["SESSION_COOKIE_NAME"] = "sessionid"
        settings["CSRF_COOKIE_NAME"] = "csrftoken"
        settings["LANGUAGE_COOKIE_NAME"] = "language"
    return settings


def email_backend(config: EnvironmentConfig) -> str:
    """Return the email backend for EMAIL_MODE.

    The mode graph sends through Microsoft Graph (``leg_platform.mail``). The mode smtp (D-143) sends
    through ``leg_platform.smtp_mail`` (Django's SMTP backend with the settings of D-143). Both fail closed; neither
    falls back to Django's default SMTP backend with its ``EMAIL_*`` settings or to the console.
    """
    if config.email_mode == EMAIL_MODE_CONSOLE:
        return "django.core.mail.backends.console.EmailBackend"
    if config.email_mode == EMAIL_MODE_SMTP:
        return "leg_platform.smtp_mail.SmtpEmailBackend"
    return "leg_platform.mail.GraphEmailBackend"


def silenced_system_checks(config: EnvironmentConfig) -> list[str]:
    """Return the deployment checks that are silenced deliberately (D-028).

    security.W021 (no HSTS preload) is always silenced, because preload is never set.
    security.W005 (no includeSubDomains) is silenced only while the operator has not enabled
    includeSubDomains, so that "check --deploy --fail-level WARNING" reports every other
    warning.
    """
    checks = ["security.W021"]
    if not config.hsts_include_subdomains:
        checks.insert(0, "security.W005")
    return checks
