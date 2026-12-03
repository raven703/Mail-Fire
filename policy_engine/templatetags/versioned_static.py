"""Content-versioned URLs for first-party assets, independent of browser cache."""
import hashlib
from functools import lru_cache
from pathlib import Path

from django import template
from django.conf import settings
from django.templatetags.static import static

register = template.Library()


@lru_cache(maxsize=256)
def asset_version(name):
    path = Path(settings.BASE_DIR) / 'static' / name
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16]


@register.simple_tag
def versioned_static(name):
    return static(name) + '?v=' + asset_version(name)

@register.simple_tag
def build_revision():
    """Revision embedded in the running application image, not the host checkout."""
    import re
    try:
        value = (Path(settings.BASE_DIR) / ".mice-build-revision").read_text().strip()
    except OSError:
        return ""
    return value if re.fullmatch(r"[0-9a-f]{40,64}", value) else ""
