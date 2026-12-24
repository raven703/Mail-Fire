"""Display-only similarity and live counts, independent of OCR decisions."""
from django.db.models import Count

from records.models import Attachment

RECENT = 2000
MAX_DISTANCE = 6
FREQUENT_MESSAGES = 10


def similar_count(pixel, phash, candidates):
    if not phash:
        return 0
    source = int(phash, 16)
    return sum(other != pixel and (source ^ value).bit_count() <= MAX_DISTANCE
               for other, value in candidates.items())


def attach_statistics(attachments):
    images = {a.pixel_sha256: a.image_phash for a in attachments if a.pixel_sha256}
    if not images:
        return
    counts = Attachment.objects.filter(pixel_sha256__in=images).values("pixel_sha256").annotate(
        copies=Count("*"), messages=Count("message_id", distinct=True))
    candidates = {}
    if any(images.values()):
        recent = Attachment.objects.filter(image_phash__isnull=False).order_by("-created_at").values_list(
            "pixel_sha256", "image_phash")[:RECENT]
        candidates = {key: int(value, 16) for key, value in recent}
    stats = {}
    for item in counts:
        pixel = item["pixel_sha256"]
        stats[pixel] = {
            "copies": item["copies"], "messages": item["messages"],
            "typical": item["messages"] >= FREQUENT_MESSAGES,
            "similar": similar_count(pixel, images[pixel], candidates),
        }
    for attachment in attachments:
        attachment.image_stats = stats.get(attachment.pixel_sha256)
