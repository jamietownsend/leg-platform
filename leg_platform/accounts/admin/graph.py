"""Administration of the E-Mail chapter (D-006, D-116, D-143): the sender and the contact address, a link to the email
texts and, with EMAIL_MODE graph (and console), the Microsoft Graph delivery. With EMAIL_MODE=smtp the Graph fields are
neither shown nor accepted; the SMTP access lives only in the environment (D-143). One row, system administrators
only."""

import logging

from django import forms
from django.conf import settings
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.http import HttpResponseRedirect
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils.formats import date_format
from django.utils.html import format_html
from django.utils.timezone import localtime
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _
from django.views.decorators.debug import sensitive_variables

from leg_platform.accounts import emails, rate_limits, security_log
from leg_platform.accounts.models import (
    CERTIFICATE_EXPIRED,
    CERTIFICATE_EXPIRING,
    GRAPH_CERTIFICATE_WARNING_DAYS,
    GraphConfiguration,
    SecurityEvent,
)
from leg_platform.environment import EMAIL_MODE_CONSOLE, EMAIL_MODE_SMTP
from leg_platform.mail import EmailDeliveryError, GraphEmailBackend
from leg_platform.smtp_mail import SmtpEmailBackend

logger = logging.getLogger(__name__)

Event = SecurityEvent.Event

GRAPH_CONFIGURATION_PK = 1
GRAPH_UPLOAD_MAX_BYTES = 16 * 1024
GRAPH_SETTING_FIELDS = ("tenant_id", "client_id", "sender_address", "contact_address")
# The fields of the chapter with EMAIL_MODE=smtp: no Graph application, no certificate (D-143).
SMTP_SETTING_FIELDS = ("sender_address", "contact_address")


class GraphConfigurationForm(forms.ModelForm):
    certificate_file = forms.FileField(
        required=False,
        label=_("Certificate file (PEM)"),
        help_text=_("The public certificate. Upload it together with the private key."),
    )
    private_key_file = forms.FileField(
        required=False,
        label=_("Private key file (PEM)"),
        help_text=_(
            "Stored encrypted and never shown again. Upload it together with the certificate."
        ),
    )

    class Meta:
        model = GraphConfiguration
        fields = GRAPH_SETTING_FIELDS

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # (private key PEM, certificate PEM) of a new upload; set in clean(), saved in save_model().
        self.new_certificate = None

    def clean(self):
        cleaned_data = super().clean()
        certificate_file = cleaned_data.get("certificate_file")
        private_key_file = cleaned_data.get("private_key_file")
        if bool(certificate_file) != bool(private_key_file):
            raise ValidationError(_("Upload the certificate and the private key together."))
        if certificate_file:
            self.new_certificate = self._read_upload(certificate_file, private_key_file)
        return cleaned_data

    @sensitive_variables("private_key_pem")
    def _read_upload(self, certificate_file, private_key_file):
        if max(certificate_file.size, private_key_file.size) > GRAPH_UPLOAD_MAX_BYTES:
            raise ValidationError(_("The file is too large."))
        certificate_pem = certificate_file.read()
        private_key_pem = private_key_file.read()
        # Checked here, so a wrong upload is a form error before anything is saved.
        GraphConfiguration.check_certificate(private_key_pem, certificate_pem)
        return private_key_pem, certificate_pem


class SmtpConfigurationForm(forms.ModelForm):
    """The form with EMAIL_MODE=smtp: only the sender and the contact address, so no Graph value and no certificate
    upload can be written while they are not shown (D-143)."""

    # Never set: the form has no certificate upload. save_model() reads it from either form.
    new_certificate = None

    class Meta:
        model = GraphConfiguration
        fields = SMTP_SETTING_FIELDS


# The fieldsets of both modes.
SENDER_FIELDSET = (
    _("Sender and contact"),
    {
        "description": _(
            "All emails are sent from the sender address; without it no email is sent. The messages of the "
            "contact form go to the contact address."
        ),
        "fields": ("sender_address", "contact_address"),
    },
)
TEXTS_FIELDSET = (
    _("Email texts"),
    {
        "description": _("The subject and the text of every email are edited under Mail texts."),
        "fields": ("mail_texts_link",),
    },
)


def smtp_mode():
    return settings.EMAIL_MODE == EMAIL_MODE_SMTP


class GraphConfigurationAdmin(admin.ModelAdmin):
    """No row can be added or deleted; only the public certificate data is displayed. With EMAIL_MODE=smtp only the
    sender, the contact address and the link to the texts are shown and accepted (``get_fieldsets``, ``get_form``)."""

    is_single_page = True  # one row: its list redirects to it, so the change form has no list to go back to (D-150)
    form = GraphConfigurationForm
    fieldsets = (
        (
            _("Microsoft Graph"),
            {
                "description": _("The application that sends the emails through Microsoft Graph."),
                "fields": ("tenant_id", "client_id", "is_ready"),
            },
        ),
        SENDER_FIELDSET,
        (
            _("Certificate"),
            {
                "fields": (
                    "certificate_subject",
                    "certificate_sha1",
                    "certificate_sha256",
                    "certificate_expiry",
                    "certificate_file",
                    "private_key_file",
                )
            },
        ),
        TEXTS_FIELDSET,
    )
    smtp_fieldsets = (
        (
            _("Sending of emails (SMTP)"),
            {
                # Only a note: host, user name and password are never shown in the administration (D-143).
                "description": _(
                    "The emails are sent through an SMTP server. Its access (server, security, user name and "
                    "password) is set in the environment file of the server (docs/DEPLOYMENT.md, section 5), not "
                    "here."
                ),
                "fields": (),
            },
        ),
        SENDER_FIELDSET,
        TEXTS_FIELDSET,
    )
    readonly_fields = (
        "is_ready",
        "certificate_subject",
        "certificate_sha1",
        "certificate_sha256",
        "certificate_expiry",
        "mail_texts_link",
    )

    @admin.display(boolean=True, description=_("ready to send"))
    def is_ready(self, obj):
        return obj.is_configured

    @admin.display(description=_("Mail texts"))
    def mail_texts_link(self, obj):
        return format_html(
            '<a href="{}">{}</a>',
            reverse("admin:accounts_emailtext_changelist"),
            _("Mail texts"),
        )

    @staticmethod
    def _certificate_details(obj):
        return obj.certificate_details() if obj.certificate_pem else None

    @admin.display(description=_("certificate subject"))
    def certificate_subject(self, obj):
        details = self._certificate_details(obj)
        return details["subject"] if details else _("No certificate stored.")

    @admin.display(description=_("SHA-1 thumbprint"))
    def certificate_sha1(self, obj):
        details = self._certificate_details(obj)
        return details["sha1"] if details else "-"

    @admin.display(description=_("SHA-256 thumbprint"))
    def certificate_sha256(self, obj):
        details = self._certificate_details(obj)
        return details["sha256"] if details else "-"

    @admin.display(description=_("expires on"))
    def certificate_expiry(self, obj):
        if obj.certificate_expires_on is None:
            return "-"
        expires = date_format(localtime(obj.certificate_expires_on), "DATETIME_FORMAT")
        status = obj.certificate_status()
        if status == CERTIFICATE_EXPIRED:
            note = gettext("The certificate has expired. Upload a new certificate.")
        elif status == CERTIFICATE_EXPIRING:
            note = gettext(
                "The certificate expires within %(days)d days. Upload a new certificate before "
                "it expires."
            ) % {"days": GRAPH_CERTIFICATE_WARNING_DAYS}
        else:
            return expires
        return format_html("{} <strong>{}</strong>", expires, note)

    def get_fieldsets(self, request, obj=None):
        return self.smtp_fieldsets if smtp_mode() else super().get_fieldsets(request, obj)

    def get_form(self, request, obj=None, **kwargs):
        if smtp_mode():
            # The form class itself has no Graph field and no upload; get_fieldsets() names no other field either.
            kwargs["form"] = SmtpConfigurationForm
        return super().get_form(request, obj, **kwargs)

    @staticmethod
    def _change_url():
        return reverse("admin:accounts_graphconfiguration_change", args=(GRAPH_CONFIGURATION_PK,))

    def get_object(self, request, object_id, from_field=None):
        if str(object_id) != str(GRAPH_CONFIGURATION_PK):
            return None
        # Checked before load(), because load() creates the row when it does not exist yet.
        if not self.has_view_or_change_permission(request):
            raise PermissionDenied
        return GraphConfiguration.load()

    def changelist_view(self, request, extra_context=None):
        if not self.has_view_or_change_permission(request):
            raise PermissionDenied
        return HttpResponseRedirect(self._change_url())

    def save_model(self, request, obj, form, change):
        # Only the fields of the form's mode are compared and written; with smtp the Graph values stay as stored.
        fields = SMTP_SETTING_FIELDS if isinstance(form, SmtpConfigurationForm) else GRAPH_SETTING_FIELDS
        with transaction.atomic():
            stored = GraphConfiguration.objects.select_for_update().get(pk=obj.pk)
            settings_changed = any(getattr(stored, name) != getattr(obj, name) for name in fields)
            if form.new_certificate is None:
                # Only the settings are written; the certificate fields keep their stored values.
                obj.save(update_fields=(*fields, "updated_at"))
            else:
                # The upload was checked in the form; set_certificate() stores it encrypted.
                obj.set_certificate(*form.new_certificate)
                security_log.record(Event.GRAPH_CERTIFICATE_UPLOADED, actor=request.user)
            if settings_changed:
                security_log.record(Event.GRAPH_CONFIGURATION_CHANGED, actor=request.user)

    def has_add_permission(self, request):
        return False

    def has_module_permission(self, request):
        return request.user.is_superuser

    def has_view_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_delete_permission(self, request, obj=None):
        return False

    # Test email: through the backend of the mode (GraphEmailBackend, or SmtpEmailBackend with EMAIL_MODE=smtp, D-143),
    # never the email framework, and only to the address of the person who asks.

    def get_urls(self):
        info = self.opts.app_label, self.opts.model_name
        # Before the default patterns: their last pattern would accept this path.
        return [
            path(
                "send-test/",
                self.admin_site.admin_view(self.send_test_view),
                name="%s_%s_send_test" % info,
            ),
            *super().get_urls(),
        ]

    @staticmethod
    def _test_refusal(configuration, address):
        """Return the reason why no test email may be sent to the address, or None."""
        if settings.EMAIL_MODE == EMAIL_MODE_SMTP:
            # The SMTP delivery needs no Microsoft Graph certificate, only the sender (D-143).
            if not configuration.sender_address:
                return _("The sender address is not set. Save it first.")
            return None
        if not configuration.is_configured:
            return _(
                "The Microsoft Graph configuration is incomplete. Save the settings and upload "
                "a certificate first."
            )
        if settings.EMAIL_MODE == EMAIL_MODE_CONSOLE:
            # No Graph request is made in console mode, so a test would not test the delivery.
            return _(
                "In console mode, no test email is sent, so the Microsoft Graph delivery is "
                "not tested."
            )
        return None

    def send_test_view(self, request):
        if not self.has_change_permission(request):
            raise PermissionDenied
        configuration = GraphConfiguration.load()
        if request.method == "POST":
            self._send_test(request, configuration)
            return HttpResponseRedirect(self._change_url())
        context = {
            **self.admin_site.each_context(request),
            "title": gettext("Send test email"),
            "opts": self.opts,
            "original": configuration,
            "address": request.user.email,
            "refusal": self._test_refusal(configuration, request.user.email),
            "smtp": settings.EMAIL_MODE == EMAIL_MODE_SMTP,
            "change_url": self._change_url(),
        }
        return TemplateResponse(request, "admin/accounts/graphconfiguration/send_test.html", context)

    def _send_test(self, request, configuration):
        address = request.user.email
        # Recorded for every attempt, also for a refused one (D-018).
        security_log.record(Event.GRAPH_TEST_EMAIL_REQUESTED, actor=request.user)
        # Test sends use the same per-address budget as other outgoing mail (D-048).
        if not rate_limits.consume(
            rate_limits.SCOPE_MAIL_ADDRESS,
            address,
            rate_limits.MAIL_ADDRESS_LIMITS,
        ):
            self.message_user(
                request,
                _("The test email limit has been reached. Try again later."),
                messages.ERROR,
            )
            return
        refusal = self._test_refusal(configuration, address)
        if refusal is not None:
            self.message_user(request, refusal, messages.ERROR)
            return
        if settings.EMAIL_MODE == EMAIL_MODE_SMTP:
            delivery, backend = "SMTP", SmtpEmailBackend
            message = emails.smtp_test_message(address, configuration.sender_address)
        else:
            delivery, backend = "Microsoft Graph", GraphEmailBackend
            message = emails.graph_test_message(address, configuration.sender_address)
        try:
            sent = backend().send_messages([message])
        except EmailDeliveryError as error:
            # The text of an EmailDeliveryError names no secret, address, token or server reply.
            logger.error("A %s test email could not be sent: %s", delivery, error)
            sent = 0
        except Exception as error:  # noqa: BLE001 - any other failure; only its class is logged
            logger.error("A %s test email could not be sent: %s.", delivery, type(error).__name__)
            sent = 0
        if sent == 1:
            self.message_user(
                request,
                gettext("A test email was sent to %(address)s.") % {"address": address},
                messages.SUCCESS,
            )
        else:
            self.message_user(
                request,
                _("The test email could not be sent. The reason is in the server log."),
                messages.ERROR,
            )
