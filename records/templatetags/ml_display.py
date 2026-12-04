from django import template

from records.ml_status import ml_status

register = template.Library()


@register.simple_tag(takes_context=True)
def current_ml_status(context):
    return context.get("ml_status") or ml_status()