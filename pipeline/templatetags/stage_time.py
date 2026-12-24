from django import template

register = template.Library()


@register.filter
def stage_duration(value):
    if value is None or value == "":
        return "—"
    seconds = max(0, float(value))
    if seconds < 60:
        return f"{seconds:.1f}".replace(".", ",") + " с"
    seconds = int(seconds)
    days, seconds = divmod(seconds, 86400)
    hours, seconds = divmod(seconds, 3600)
    minutes, seconds = divmod(seconds, 60)
    if days:
        return f"{days} д {hours} ч"
    if hours:
        return f"{hours} ч {minutes} мин"
    return f"{minutes} мин {seconds} с"
