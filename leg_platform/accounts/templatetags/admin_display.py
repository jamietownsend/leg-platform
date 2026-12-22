"""Display filter for the breadcrumbs of the administration, and the check for its ways back.

Django 6.1 ships ``admin_filters.to_object_display_value``; Django 6.0 (the declared minimum) does
not, so the admin templates load this equivalent library instead.
"""

from django import template
from django.contrib import admin
from django.contrib.admin.utils import display_for_value

register = template.Library()

# Django's default empty-value marker of the administration.
EMPTY_VALUE_DISPLAY = "-"


@register.filter
def to_object_display_value(value):
    return display_for_value(str(value), EMPTY_VALUE_DISPLAY)


@register.simple_tag(takes_context=True)
def admin_may_view(context, opts, obj=None):
    """True when the account of the request may view the model of ``opts`` (or ``obj``): the ModelAdmin decides.

    The breadcrumb of the confirmation and history pages links the list and the object only then (D-150); a link is no
    authorisation, the views check the right again.
    """
    request = context.get("request")
    model_admin = admin.site._registry.get(opts.model)
    if request is None or model_admin is None:
        return False
    return bool(model_admin.has_view_permission(request, obj))
