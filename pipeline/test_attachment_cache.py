import base64
import collections
from concurrent.futures import ThreadPoolExecutor
from email.message import EmailMessage
import io
import json
from threading import Lock
from time import sleep
from types import SimpleNamespace
from unittest.mock import patch
import zipfile

from django.test import SimpleTestCase, TestCase

from app.attachment_results import identity
from app.mail import parse_mail
from app.unified_analysis import analyze_message
from pipeline.analysis import validate
from pipeline.attachment_cache import analyze
from records import result_cache


class MemoryRedis:
    def __init__(self):
        self.data = {}
        self.lock = Lock()

    def __call__(self, _url, command, *args):
        with self.lock:
            if command == "GET":
                return self.data.get(args[0])
            if command == "SET":
                key, value, *options = args
                if "NX" in options and key in self.data:
                    return None
                self.data[key] = value.encode()
                return b"OK"
            if command == "EVAL":
                _, _, key, token = args
                if self.data.get(key) == token.encode():
                    del self.data[key]
                return b"ok"
            raise AssertionError(command)


class AttachmentCacheTests(SimpleTestCase):
    def mail(self, name, data, number=0, outgoing=False, other=None):
        msg = EmailMessage()
        msg["From"] = "a@corp.test" if outgoing else "x@extern.test"
        msg["To"] = "x@extern.test" if outgoing else "a@corp.test"
        msg["Subject"] = f"Synthetic {number}"
        msg.set_content(f"Body {number}")
        msg.add_attachment(data, maintype="application", subtype="octet-stream", filename=name)
        if other:
            msg.add_attachment(other, maintype="application", subtype="octet-stream", filename="other.zip")
        return msg.as_bytes()

    def parser(self, op, data):
        if op == "attachment_manifest":
            return {"attachments": [identity(*row) for row in parse_mail(data)["attachments"]]}
        payload = json.loads(data)
        return analyze_message(payload, self.fail)

    def run_mail(self, original, parser=None):
        configuration = {"groups": [], "references": [], "internal_domains": "corp.test",
                         "settings": {"detectors": {"static_files": True, "secrets": False}}}
        payload = {"original": base64.b64encode(original).decode(),
                   "configuration": configuration, "ocr_enabled": False}
        return analyze(original, payload, validate, [200, 104857600], parser or self.parser)

    def static_scan(self, data, name, **kwargs):
        if name != "body.txt":
            self.calls["static"] += 1
        return {"engines": {"yara": "OK"}, "findings": [{"filename": name, "category": "YARA"}]}

    def start_cache(self):
        redis = patch("records.result_cache.redis_request", new=MemoryRedis())
        revision = patch.dict("os.environ", {"MICE_NATIVE_CACHE_REVISION": "local-test",
                                             "MICE_INFERENCE_CACHE_REVISION": "local-test"}, clear=False)
        self.addCleanup(redis.stop)
        self.addCleanup(revision.stop)
        redis.start()
        revision.start()
        self.calls = collections.Counter()

    def test_ten_messages_renames_direction_and_provenance(self):
        from app.extraction import extract
        from app.rule_scope import with_direction

        self.start_cache()
        with patch("app.extraction.extract", wraps=extract) as extraction, patch(
            "app.advanced_detectors.static_scan", side_effect=self.static_scan
        ):
            results = [self.run_mail(self.mail(f"file-{i}.txt", b"sample attachment", i, bool(i % 2)))
                       for i in range(10)]
        self.assertEqual(extraction.call_count, 1)
        self.assertEqual(self.calls["static"], 1)
        ids = set()
        for i, (_, parsed, rows, evidence) in enumerate(results):
            row, = rows
            self.assertEqual(row["text"], "sample attachment")
            ids.add(row["id"])
            direction = with_direction({"internal_domains": "corp.test"}, parsed["sender"], parsed["recipients"])
            self.assertEqual(direction["mail_direction"], "OUTBOUND" if i % 2 else "INBOUND")
            self.assertTrue(any(f["document_id"] == row["id"] and f["filename"] == f"file-{i}.txt"
                                for f in evidence["findings"]))
        self.assertEqual(len(ids), 10)

    def test_archive_cache_charges_this_messages_remaining_budget(self):
        def archive(children):
            dest = io.BytesIO()
            with zipfile.ZipFile(dest, "w") as result:
                for name, data in children:
                    result.writestr(name, data)
            return dest.getvalue()

        inner = archive([("text.txt", b"nested data")])
        outer = archive([("nested.zip", inner)])
        extra = archive([("extra.txt", b"x")])
        self.start_cache()
        settings = SimpleNamespace(max_message_bytes=2**20, max_expanded_bytes=2**20, max_objects=3, max_archive_depth=3)
        with patch("app.unified_analysis.settings", return_value=settings), patch(
            "app.extraction.settings", return_value=settings
        ), patch("app.advanced_detectors.static_scan", side_effect=self.static_scan):
            _, _, first, _ = self.run_mail(self.mail("outer.zip", outer))
            _, _, twice, _ = self.run_mail(self.mail("outer.zip", outer, 2, other=extra))
        self.assertEqual(first[0]["status"], "ANALYZED")
        self.assertEqual(twice[0]["status"], "PARTIAL")
        self.assertNotIn("nested data", twice[0]["text"])

    def test_static_only_cache_allows_native_retry_to_fill_entry(self):
        from app.extraction import extract

        original = self.mail("sample.txt", b"sample attachment")
        self.start_cache()
        with patch("app.extraction.extract", side_effect=[
            ("", "FAILED", {"error": "TemporaryFailure"}),
            extract(b"sample attachment", "sample.txt", use_ocr=False),
        ]) as handler, patch("app.advanced_detectors.static_scan", side_effect=self.static_scan):
            _, _, first, _ = self.run_mail(original)
            _, _, second, _ = self.run_mail(original)
            _, _, third, _ = self.run_mail(original)
        self.assertEqual(first[0]["status"], "FAILED")
        self.assertEqual(second[0]["status"], "ANALYZED")
        self.assertEqual(second[0]["text"], third[0]["text"])
        self.assertEqual(handler.call_count, 2)
        # The post-extraction static input changes once; its warm value is then reused.
        self.assertEqual(self.calls["static"], 2)

    def test_completed_native_stage_keeps_pending_ocr(self):
        self.start_cache()
        with patch("app.extraction.extract", return_value=("native", "PARTIAL", {"ocr_required": True})) as handler, patch(
            "app.advanced_detectors.static_scan", side_effect=self.static_scan
        ):
            _, _, first, _ = self.run_mail(self.mail("sample.pdf", b"pdf fixture"))
            _, _, second, _ = self.run_mail(self.mail("renamed.pdf", b"pdf fixture", 2))
        self.assertEqual(handler.call_count, 1)
        self.assertEqual(second[0]["status"], "PARTIAL")
        self.assertTrue(second[0]["details"]["ocr_required"])
        self.assertEqual(second[0]["details"], first[0]["details"])

    def test_failed_value_retry_and_redis_outage(self):
        self.start_cache()
        values = iter([{"ok": False}, {"ok": True}])
        def run():
            return result_cache.reuse("test", "text", lambda: next(values), lambda v: v["ok"])
        self.assertFalse(run()["ok"])
        self.assertTrue(run()["ok"])
        self.assertTrue(run()["ok"])
        with patch("records.result_cache.redis_request", side_effect=OSError):
            self.assertEqual(result_cache.reuse("test", "text", lambda: 23, bool), 23)

    def test_simultaneous_workers_share_one_handler_call(self):
        self.start_cache()
        def compute():
            self.calls["handler"] += 1
            sleep(.12)
            return {"value": "ok"}
        with ThreadPoolExecutor(5) as pool:
            outcomes = list(pool.map(lambda _: result_cache.reuse("shared", "text", compute, bool), range(5)))
        self.assertEqual(outcomes, [{"value": "ok"}] * 5)
        self.assertEqual(self.calls["handler"], 1)

    def test_model_artifact_and_inference_parameters_invalidate(self):
        from app.ml_runtime import infer_models
        import hashlib

        self.start_cache()
        def predict(weights, context):
            model = SimpleNamespace(id="test", category_id="test", engine="rubert", active=False,
                                    metrics={"threshold": .7}, artifact=weights)
            rule = {"id": "test", "kind": "ml", "config": {"context": context,
                    "model_sha256": hashlib.sha256(weights).hexdigest()}}
            return infer_models([model], "same input", rules=[rule], attachment=True,
                                attachment_identity=["sha", ".txt", "text/plain"])
        with patch("app.ml_engines.infer_binary", return_value={"category": "test", "confidence": .8}) as infer:
            result = predict(b"first", {"context_size": 128})
            self.assertEqual(predict(b"first", {"context_size": 128})[0][0]["confidence"], result[0][0]["confidence"])
            predict(b"second", {"context_size": 128})
            predict(b"second", {"context_size": 256})
        self.assertFalse(result[1])
        self.assertEqual(infer.call_count, 3)

    def test_russian_docs_reapplies_rules_and_recovers_after_failure(self):
        from pipeline.visual_detection import classify_attachment

        self.start_cache()
        def pages(_raw, name, **kwargs):
            yield {"pages": [{"image": "YQ==", "page": 1, "index": 0, "part": name}], "errors": []}

        def rules(identifier, threshold=.6):
            return [{"id": identifier, "config": {"method": "russian_docs", "min_similarity": threshold,
                                                  "doc_types": ["passport_ru"]}}]

        recognized = [{"doc_type": "passport_ru", "score": .9, "label": "test", "box": [0, 0, 1, 1]}]
        with patch.dict("os.environ", {"MICE_VISUAL_CACHE_REVISION": "visual-test"}), patch(
            "pipeline.visual_detection.page_batches", side_effect=pages
        ), patch("pipeline.visual_detection.decode"), patch("app.russian_docs.recognize",
             side_effect=[RuntimeError, recognized, recognized]) as recognize:
            _, errors = classify_attachment(b"image", "first.png", "image/png", "first", rules("a"))
            self.assertTrue(errors)
            first, errors = classify_attachment(b"image", "first.png", "image/png", "first", rules("a"))
            second, _ = classify_attachment(b"image", "new.png", "image/png", "second", rules("b"))
            classify_attachment(b"image", "new.png", "image/png", "second", rules("b", .7))
        self.assertFalse(errors)
        self.assertEqual(recognize.call_count, 3)
        self.assertEqual(first[0]["rule_id"], "a")
        self.assertEqual(second[0]["rule_id"], "b")
        self.assertEqual(second[0]["document_id"], "second")
        self.assertEqual(second[0]["visual"]["part"], "new.png")




class AttachmentCacheDatabaseTests(TestCase):
    def test_completed_dino_index_is_reused_and_rebound(self):
        from records.models import Attachment, Blob, Message
        from pipeline.visual_detection import ensure_index
        import hashlib

        def blob(raw):
            return Blob.objects.create(sha=hashlib.sha256(raw).hexdigest(), data=raw, size=len(raw))

        source = blob(b"same picture")
        def attachment(name, mail):
            message = Message.objects.create(original_sha_ref=blob(mail), format="eml")
            return Attachment.objects.create(message=message, blob_sha_ref=source, name=name, mime="image/png")

        first = attachment("old.png", b"first mail")
        second = attachment("new.png", b"second mail")
        row = {"page": 1, "page_index": 0, "part": first.name, "box": [0, 0, 1, 1],
               "rotation": 0, "embedding": [1.0] + [0.0] * 383}
        with patch("records.result_cache.redis_request", new=MemoryRedis()), patch(
            "pipeline.visual_detection.make_rows", return_value=([row], [], 1)
        ) as handler:
            with patch.dict("os.environ", {"MICE_VISUAL_CACHE_REVISION": "initial"}):
                original = ensure_index(first)
                copied = ensure_index(second)
                self.assertEqual(handler.call_count, 1)
                self.assertEqual(copied.regions.get().part, second.name)
                self.assertNotEqual(copied.pk, original.pk)
            with patch.dict("os.environ", {"MICE_VISUAL_CACHE_REVISION": "changed"}):
                ensure_index(second)
                self.assertEqual(handler.call_count, 2)

    def test_monitor_aggregates_all_stages_for_the_selected_period(self):
        from datetime import timedelta
        from django.utils import timezone
        from pipeline.models import WorkItem
        from pipeline.ocr_monitoring import attachment_statistics

        text = WorkItem.objects.create(kind="analysis.analyze", queue="analysis",
            deduplication_key="attachment-stats-text", output={
                "attachment_cache_text_requests": 2, "attachment_cache_text_hits": 1,
                "attachment_cache_text_misses": 1, "attachment_cache_text_calls": 1})
        WorkItem.objects.filter(pk=text.pk).update(created_at=timezone.now() - timedelta(hours=2))
        WorkItem.objects.create(kind="ocr.complete", queue="ocr", deduplication_key="attachment-stats-ocr",
            output={"ocr_cache_requests": 1, "ocr_cache_hits": 1, "ocr_cache_misses": 0, "ocr_parser_calls": 0})
        hour = attachment_statistics("1")
        day = attachment_statistics("24")
        self.assertEqual(hour[0]["requests"], 0)
        self.assertEqual(day[0]["percent"], 50.0)
        self.assertEqual(hour[1]["percent"], 100.0)
        self.assertEqual(hour[1]["calls"], 0)
