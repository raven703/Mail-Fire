from types import SimpleNamespace
from unittest.mock import patch

from django.test import TestCase
from django.template.loader import get_template
from pgvector.django import CosineDistance

from pipeline.visual_detection import analyze_message, needed
from records.models import Attachment, Blob, Message, Reference, VisualIndex, VisualRegion
from records.references import prepare_reference
from app.document_templates import TEMPLATES
from app.visual_vectors import MODEL


class VisualReferenceTests(TestCase):
    def test_builtin_template_without_sample(self):
        kind = next(iter(TEMPLATES))
        prepared = prepare_reference(b"", "", kind, None)
        self.assertIn("document_template", prepared["fingerprint"])

    def test_independent_archive_switch(self):
        self.assertTrue(needed({"settings": {"visual_detection": {"enabled": False, "index_all": True}}}))
        self.assertFalse(needed({}))

    def test_vector_index_and_cascade(self):
        blob = Blob.objects.create(sha="a"*64, data=b"x", size=1)
        ref = Reference.objects.create(name="stamp", blob_sha_ref=blob, text="", fingerprint={})
        index = VisualIndex.objects.create(reference=ref, source_sha=blob.sha, model=MODEL, complete=True)
        vector = [1.] + [0.]*383
        VisualRegion.objects.create(index=index, page=1, page_index=0, box=[0,0,1,1], embedding=vector)
        hit = VisualRegion.objects.annotate(distance=CosineDistance("embedding", vector)).get(index=index)
        self.assertAlmostEqual(hit.distance, 0)
        ref.delete()
        self.assertFalse(VisualRegion.objects.filter(pk=hit.pk).exists())

    def test_all_supported_attachments_are_visited(self):
        blob = Blob.objects.create(sha="b"*64, data=b"x", size=1)
        message = Message.objects.create(original_sha_ref=blob, format="EML")
        for name in ("first.pdf", "second.png"):
            Attachment.objects.create(message=message, blob_sha_ref=blob, name=name,
                                      mime="application/pdf" if name.endswith(".pdf") else "image/png",
                                      status="ANALYZED", text="passport")
        with patch("pipeline.visual_detection.ensure_index", return_value=SimpleNamespace(errors=[])) as ensure:
            hits, errors, count = analyze_message(message, {"settings":{"visual_detection":{"index_all":True}}})
        self.assertEqual(ensure.call_count, 2)
        self.assertEqual(count, 2)
        self.assertEqual(errors, [])

    def test_templates_compile(self):
        for name in ("records/references.html", "records/visual_references.html", "records/_visual_sample_preview.html", "records/_evidence_category_body.html"):
            get_template(name)
