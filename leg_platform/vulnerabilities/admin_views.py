"""The page "Security updates" of the administration (D-145): system administrators with a completed second factor only.

* The findings of the last hourly check, the time of the last successful check, the address the warnings go to.
* The one option: lock automatically when a severe vulnerability is exploited (CISA KEV) and no update can be installed
  (default off = mail only). Each change is the security event ``security_watch_changed``.
* The kill switch: a confirmation page (GET), the lock on POST with the CSRF token (``admin_view``). The lock mail goes
  out first, then the request flag is written (``watch.request_lock``). The application can never unlock: that is
  ``sudo leg-unlock`` on the server.

No permission gives access (like the log menu, D-120): ``is_superuser`` and ``is_second_factor_complete`` are checked
in every view, in addition to ``PortalAdminSite.has_permission`` and the second-factor middleware.
"""

from datetime import datetime

from django import forms
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import HttpResponseNotAllowed, HttpResponseRedirect
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy

from leg_platform import log_views
from leg_platform.accounts import security_log
from leg_platform.accounts.models import SecurityEvent, SecurityWatch
from leg_platform.accounts.second_factor import is_second_factor_complete
from leg_platform.vulnerabilities import lock, watch

LOCK_NOT_SET_UP = gettext_lazy(
    "The emergency lock is not set up on this server. Whoever runs the server sets it up (operating guide "
    "docs/DEPLOYMENT.md, section 12.6). Until then the portal cannot be locked, neither by hand nor automatically."
)


def require_system_administrator(request):
    user = request.user
    if not (user.is_authenticated and user.is_active and user.is_superuser and is_second_factor_complete(user)):
        raise PermissionDenied


class WatchForm(forms.ModelForm):
    class Meta:
        model = SecurityWatch
        fields = ["lock_when_exploited"]


def _time(value):
    return datetime.fromisoformat(value) if value else None


def _context(request, form):
    row = SecurityWatch.load()
    state = row.state if isinstance(row.state, dict) else {}
    return {
        **log_views.admin.site.each_context(request),
        "title": _("Security updates"),
        "form": form,
        "findings": state.get("findings") or [],
        "last_success": _time(state.get("last_success")),
        "failing_since": _time(state.get("failing_since")),
        "locked": lock.instance_is_locked(),
        "lock_unavailable": bool(state.get("lock_unavailable")),
        "lock_not_set_up": LOCK_NOT_SET_UP,
        "lock_when_exploited": row.lock_when_exploited,
        "lock_available": lock.instance_can_request(),
        "recipient": watch.recipient(),
        "logmenu_url": reverse("admin:logmenu") + "#logmenu-notify",
    }


def page(request):
    require_system_administrator(request)
    if request.method != "GET":
        return HttpResponseNotAllowed(["GET"])
    return TemplateResponse(
        request, "admin/security_updates/page.html", _context(request, WatchForm(instance=SecurityWatch.load()))
    )


def settings_view(request):
    require_system_administrator(request)
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    with transaction.atomic():
        SecurityWatch.objects.get_or_create(pk=1)
        row = SecurityWatch.objects.select_for_update().get(pk=1)
        before = row.lock_when_exploited
        form = WatchForm(request.POST, instance=row)
        if not form.is_valid():
            return TemplateResponse(request, "admin/security_updates/page.html", _context(request, form), status=400)
        form.save()
        if row.lock_when_exploited != before:
            security_log.record(
                SecurityEvent.Event.SECURITY_WATCH_CHANGED, actor=request.user,
                detail="automatic lock " + ("on" if row.lock_when_exploited else "off"),
            )
    messages.success(request, _("The setting was saved."))
    return HttpResponseRedirect(reverse("admin:security_updates"))


def lock_view(request):
    """GET: the confirmation page. POST: lock. A GET never locks."""
    require_system_administrator(request)
    if request.method not in ("GET", "POST"):
        return HttpResponseNotAllowed(["GET", "POST"])
    context = {
        **log_views.admin.site.each_context(request),
        "title": _("Lock the portal"),
        "recipient": watch.recipient(),
        "lock_available": lock.instance_can_request(),
        "lock_not_set_up": LOCK_NOT_SET_UP,
        "back_url": reverse("admin:security_updates"),
    }
    if request.method == "GET":
        return TemplateResponse(request, "admin/security_updates/lock_confirm.html", context)
    if lock.instance_is_locked():
        return TemplateResponse(request, "admin/security_updates/locked.html", {**context, "mailed": None})
    try:
        mailed = watch.request_lock(cause={"kind": "manual"}, actor=request.user)
    except lock.LockUnavailable:
        messages.error(request, LOCK_NOT_SET_UP)
        return HttpResponseRedirect(reverse("admin:security_updates"))
    return TemplateResponse(request, "admin/security_updates/locked.html", {**context, "mailed": mailed})
