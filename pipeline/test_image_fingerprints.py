from io import BytesIO
from unittest import skipUnless
from importlib.util import find_spec
from unittest.mock import patch

from django.test import SimpleTestCase

from app.image_fingerprints import fingerprints
from pipeline.ocr import pixel_key
from records.image_statistics import attach_statistics, similar_count
from records.models import Attachment


@skipUnless(find_spec("PIL") and find_spec("bs4"), "Requires parser image dependencies")
class ImageFingerprintTests(SimpleTestCase):
    def setUp(self):
        from PIL import Image
        self.image = Image.new("RGBA", (90, 40), "white")
        self.image.paste("black", (20, 7, 42, 30))

    def plan(self, label):
        from PIL import PngImagePlugin
        from app.ocr_pages import run
        metadata = PngImagePlugin.PngInfo()
        metadata.add_text("Comment", label)
        stream = BytesIO()
        self.image.save(stream, format="PNG", pnginfo=metadata)
        data = stream.getvalue()
        return data, run(data, "stamp.png", {})["documents"][0]

    def test_metadata_only_can_reuse_page_but_not_plan(self):
        original, a = self.plan("a")
        edited, b = self.plan("b")
        self.assertNotEqual(original, edited)
        self.assertEqual(a["pixel_sha256"], b["pixel_sha256"])
        self.assertEqual(a["phash"], b["phash"])
        row = Attachment(pixel_sha256=a["pixel_sha256"])
        self.assertIsNone(pixel_key(row, None))
        self.assertEqual(pixel_key(row, (0, 1)), b["pixel_sha256"])

    def test_alpha_change_with_same_phash_never_counts_as_exact(self):
        a = fingerprints(self.image)
        self.image.putpixel((0, 0), (255, 255, 255, 0))
        b = fingerprints(self.image)
        self.assertNotEqual(a["pixel_sha256"], b["pixel_sha256"])
        self.assertEqual(a["phash"], b["phash"])
        self.image.putpixel((0, 0), (0, 0, 0, 255))
        self.assertNotEqual(a["pixel_sha256"], fingerprints(self.image)["pixel_sha256"])

    def test_limits_and_flat_images(self):
        from PIL import Image
        self.assertFalse(fingerprints(Image.new("L", (1001, 1000))))
        self.assertIsNone(fingerprints(Image.new("RGB", (20, 30)))["phash"])
        with patch.object(self.image, "n_frames", 2, create=True):
            self.assertFalse(fingerprints(self.image))


class ImageStatsTests(SimpleTestCase):
    def test_distance_and_counting(self):
        self.assertEqual(similar_count("a", "0", {"a": 0, "b": 63, "c": 127}), 1)
        row = Attachment(pixel_sha256="a", image_phash="0")
        with patch("records.image_statistics.Attachment.objects.filter") as query:
            query.return_value.values.return_value.annotate.return_value = [
                {"pixel_sha256": "a", "messages": 10, "copies": 12}]
            query.return_value.order_by.return_value.values_list.return_value = [
                ("a", "0"), ("b", "1"), ("b", "1"), ("c", "ff")]
            attach_statistics([row])
            self.assertEqual(row.image_stats, {"messages": 10, "copies": 12, "similar": 1, "typical": True})
