from django import forms, template

register = template.Library()


@register.filter
def settings_widget(field):
    """Keep the original Django widget, including multi-value names and validation."""
    if isinstance(field.field.widget, (forms.CheckboxInput, forms.CheckboxSelectMultiple)):
        return field.as_widget(attrs={"role": "switch"})
    return field
