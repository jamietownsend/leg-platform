"""Views of the management area (D-077). Every view uses ``leg_platform.management.access``."""

from dataclasses import dataclass

from django.contrib import admin, messages
from django.core.exceptions import SuspiciousOperation, ValidationError
from django.http import Http404, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.translation import gettext as _
from django.utils.translation import ngettext
from django.views import View
from django.views.generic import TemplateView

from leg_platform.accounts.models import EmailText
from leg_platform.community import addressing, grid_operator, problems, settings_service
from leg_platform.community.application_common import ApplicationError
from leg_platform.community.models import LEGAL_MINIMUM_QUOTA_PERCENT, GridOperator, ManagementSettings
from leg_platform.community.settings_service import EDITABLE_FIELDS
from leg_platform.management import navigation, overview_tasks
from leg_platform.management.access import ManagementAccessMixin
from leg_platform.management.deadline_forms import DEADLINES, MAX_DIGITS, DeadlinesForm, RunTimeForm
from leg_platform.management.forms import ADDRESS_FIELDS, ManagementSettingsForm, NotificationEmailForm


@dataclass(frozen=True)
class ProblemList:
    """A list that can have problems (key of ``problem_counts``, URL name, texts), in menu order."""

    key: str
    url_name: str
    name: object
    text: object


PROBLEM_LISTS = (
    ProblemList(
        "locations", "management:locations", lambda: _("Locations"),
        lambda count: ngettext(
            "%(count)d location with a problem", "%(count)d locations with a problem", count
        ) % {"count": count},
    ),
    ProblemList(
        "legs", "management:legs", lambda: _("LEGs"),
        lambda count: ngettext("%(count)d LEG with a problem", "%(count)d LEGs with a problem", count)
        % {"count": count},
    ),
    ProblemList(
        "metering_points", "management:metering_points",
        lambda: _("Metering points"),
        lambda count: ngettext(
            "%(count)d metering point with a problem", "%(count)d metering points with a problem", count
        ) % {"count": count},
    ),
)


class OverviewView(ManagementAccessMixin, TemplateView):
    """The start page: the work of the staff (the queues of the onboarding, ``overview_tasks``), then a row per list
    with problems, each linking to its list with the problem filter on.

    No summary "Filter problems" button: it could open only one list while counting all. The queues and the problems of
    the lists are two different things and are not added up."""

    template_name = "management/overview.html"

    def get_context_data(self, **kwargs):
        counts = problems.problem_counts(only=[entry.key for entry in PROBLEM_LISTS])
        rows = []
        for entry in PROBLEM_LISTS:
            count = counts[entry.key]
            if count:
                url = reverse(entry.url_name) + "?problems=1"
                rows.append(
                    {
                        "name": entry.name(),
                        "text": entry.text(count),
                        "count": count,
                        "url": url,
                        "label": _("Go to the list %(name)s") % {"name": entry.name()},
                    }
                )
        return super().get_context_data(
            page_title=_("Overview"),
            task_rows=overview_tasks.task_rows(self.request),
            problem_lists=rows,
            **kwargs,
        )


class SettingsFieldCheckView(ManagementAccessMixin, View):
    """Validate one settings field on blur (``settings-validate.js``); returns the form's own message (D-084). Saves nothing."""

    http_method_names = ["get"]

    def get(self, request):
        name = request.GET.get("field", "")
        if name not in EDITABLE_FIELDS:
            raise Http404
        value = request.GET.get("value", "")[:200]
        form = ManagementSettingsForm({name: value})
        form.full_clean()
        errors = form.errors.get(name)
        return JsonResponse({"message": str(errors[0]) if errors else ""})


def days_text(value):
    """The value of a deadline field for the closed row of its block: "2 days", or nothing when the typed text is no
    whole number (the block is open then, the text stands in the field with the error)."""
    text = str("" if value is None else value).strip()
    if text.isascii() and text.isdigit() and len(text) <= MAX_DIGITS:
        count = int(text)
        return ngettext("%(count)d day", "%(count)d days", count) % {"count": count}
    return ""


class SettingsView(ManagementAccessMixin, View):
    """The settings page: every staff account may show and save it (D-086). Three forms, each with its own button: the
    cards sender, metering points and quota; the time of the address directory (``RunTimeView``); the reminders and
    deadlines (``DeadlinesView``).

    The sender address is checked against the directory on the server when the page is shown."""

    template_name = "management/settings.html"
    http_method_names = ["get", "head", "options", "post"]

    def get(self, request):
        row = ManagementSettings.load()
        form = ManagementSettingsForm(instance=row)
        return self.show(request, form, self.address_check(row.sender_address(), row.sender_suggestion_dismissed_for))

    def post(self, request):
        action = request.POST.get("action", "save")
        if action not in ("save", "accept_suggestion", "dismiss_suggestion"):
            raise SuspiciousOperation("Unknown action.")
        row = ManagementSettings.load()
        form = ManagementSettingsForm(request.POST, instance=row)
        valid = form.is_valid()
        if action == "save":
            if valid:
                settings_service.update(form.settings_values(), request.user)
                messages.success(request, _("Saved."))
                return redirect("management:settings")
            return self.show(request, form, {})
        return self.decide_suggestion(request, form, action)

    def decide_suggestion(self, request, form, action):
        """"Accept" puts the suggestion into the fields (saved only with "Save"); "Do not accept" remembers the address."""
        initial = {name: form.data.get(name, "") for name in form.fields}
        suggestion = None
        if form.sender_fields_are_valid():
            values = tuple(form.cleaned_data[name] for name in ADDRESS_FIELDS)
            suggestion = addressing.suggest_correction(*values)
            if suggestion is not None and action == "accept_suggestion":
                initial.update(zip(ADDRESS_FIELDS, suggestion.as_tuple(), strict=True))
                settings_service.accept_sender_suggestion(suggestion, request.user)
            elif suggestion is not None:
                settings_service.dismiss_sender_suggestion(addressing.address_signature(*values), request.user)
        row = ManagementSettings.load()
        shown = tuple(initial[name].strip() for name in ADDRESS_FIELDS)
        return self.show(
            request,
            ManagementSettingsForm(initial=initial),
            self.address_check(shown, row.sender_suggestion_dismissed_for),
        )

    @staticmethod
    def address_check(address, dismissed_for):
        """The banner or notice about the sender address: ``{"suggestion": text}`` or ``{"notice": text}``; ``{}`` for an incomplete one."""
        if not all(address):
            return {}
        check = addressing.check_address(*address)
        if check.suggestion is not None:
            if addressing.address_signature(*address) == dismissed_for:
                return {}
            return {"suggestion": addressing.suggestion_banner_text(check.suggestion)}
        if check.not_found_notice:
            return {"notice": check.not_found_notice}
        return {}

    def show(self, request, form, check, deadline_form=None, run_time_form=None, notification_form=None):
        mail_text_link = (
            reverse("admin:accounts_emailtext_changelist")
            if any(request.user.has_perm(permission) for permission in navigation.EMAIL_TEXT_PERMISSIONS) else ""
        )
        deadline_form = deadline_form or DeadlinesForm.from_settings()
        run_time_form = run_time_form or RunTimeForm.from_settings()
        notification_form = notification_form or NotificationEmailForm.from_settings()
        deadline_rows = [
            {
                "name": deadline.name,
                "trigger": deadline.trigger,
                "recipient": deadline.recipient,
                "mail_texts": [EmailText.Key(key).label for key in deadline.mail_keys],
                "effect": deadline.effect,
                "field": deadline_form[deadline.field],
                "value_text": days_text(deadline_form[deadline.field].value()),
            }
            for deadline in DEADLINES
        ]
        return render(
            request,
            self.template_name,
            {
                "page_title": _("Settings"),
                "form": form,
                "deadline_form": deadline_form,
                "run_time_form": run_time_form,
                "notification_form": notification_form,
                "deadline_rows": deadline_rows,
                "mail_text_link": mail_text_link,
                "suggestion_text": check.get("suggestion", ""),
                "notice_text": check.get("notice", ""),
                "operator_name": grid_operator.name(),
                "operator_missing": not grid_operator.is_set(),
                "operator_url": self.operator_admin_url(request),
                "quota_hint": _("Applies to all LEGs. The law requires at least %(minimum)d %%.")
                % {"minimum": LEGAL_MINIMUM_QUOTA_PERCENT},
            },
        )

    @staticmethod
    def operator_admin_url(request):
        """The admin URL of the grid operator form if the account may open it (D-086), else empty."""
        model_admin = admin.site._registry.get(GridOperator)
        if model_admin is None or not model_admin.has_view_permission(request):
            return ""
        return reverse("admin:community_gridoperator_change", args=(1,))


class NotificationEmailView(SettingsView):
    """POST: the email for new processes (D-155; its own small block of the settings page). A GET leads back. Every
    staff account that may save the settings may save it (D-086); the service checks the address again and records the
    change in the history without the address."""

    http_method_names = ["get", "head", "options", "post"]

    def get(self, request):
        return redirect("management:settings")

    def post(self, request):
        form = NotificationEmailForm(request.POST)
        if not form.is_valid():
            row = ManagementSettings.load()
            return self.show(
                request, ManagementSettingsForm(instance=row),
                self.address_check(row.sender_address(), row.sender_suggestion_dismissed_for), notification_form=form,
            )
        try:
            settings_service.set_notification_email(form.cleaned_data["notification_email"], request.user)
        except ValidationError as error:
            # The service checks again: the sender may have been set to this address since the form check.
            form.add_error("notification_email", error)
            row = ManagementSettings.load()
            return self.show(
                request, ManagementSettingsForm(instance=row),
                self.address_check(row.sender_address(), row.sender_suggestion_dismissed_for), notification_form=form,
            )
        except ApplicationError:
            # The account lost its staff access since the access check of this request: refused like any non-staff one.
            raise Http404 from None
        messages.success(request, _("Saved."))
        return redirect("management:settings")
