from unittest.mock import patch

from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from app.ocr_limits import sampled_pages
from pipeline.ingestion import accept
from pipeline.models import WorkItem
from pipeline.ocr import complete, enqueue_deep, enqueue_initial
from pipeline.ocr_monitoring import cache_statistics, recent_attachments
from pipeline.parser_errors import ParserUnavailable
from pipeline.services import claim, retry
from records.models import Attachment
from records.ocr_settings import defaults


class SamplingTests(SimpleTestCase):
    def test_sparse_required_pages_and_fast_mode(self):
        self.assertEqual(sampled_pages(50, "fast", {4, 17, 26, 42}), [4, 26, 42])
        self.assertEqual(sampled_pages(100, "adaptive", {2, 99}), [2, 99])

    def test_sizes_and_endpoints(self):
        for total, count in [(0, 0), (1, 1), (5, 5), (10, 5), (11, 5), (20, 5), (21, 7), (50, 7),
                             (51, 10), (100, 10), (101, 15), (601, 15)]:
            selected = sampled_pages(total)
            self.assertEqual(len(selected), count)
            if total:
                self.assertEqual((selected[0], selected[-1]), (1, total))
                self.assertEqual(selected, sorted(set(selected)))
            if count > 1:
                gaps = [b - a for a, b in zip(selected, selected[1:])]
                self.assertLessEqual(max(gaps) - min(gaps), 1)


@override_settings(MICE_UNIFIED_ANALYSIS_ENABLED=True, MICE_OCR_ENABLED=True)
class OCRCheckpointTests(TestCase):
    def setUp(self):
        self.mail = accept(b"Subject: OCR\r\n\r\nbody", "upload", "ocr-test", "test.eml").message
        self.row = Attachment.objects.create(
            message=self.mail, blob_sha_ref=self.mail.original_sha_ref, name="scan.pdf", mime="application/pdf",
            text="native", status="PARTIAL", details={
                "ocr_required": True, "native_text_ranges": [[0, 6]], "text_provenance_version": 1,
            },
        )
        self.upstream = WorkItem.objects.get(kind="analysis.analyze", payload__message_id=self.mail.pk)
        self.upstream.status = "DONE"
        self.upstream.output = {"text": "body", "attachment_ids": [self.row.pk]}
        self.upstream.save()
        self.plan = {"documents": [{"name": "scan.pdf", "pages": 11, "required": list(range(1, 12))}],
                     "incomplete": False}

    def run_ocr(self, job, handler):
        with patch("pipeline.ocr.call", side_effect=handler):
            complete(claim(job.pk, "ocr-test"))
        job.refresh_from_db()
        self.row.refresh_from_db()

    @staticmethod
    def result(page):
        text = f"ocr-{page}"
        return {"regions": [{"text": text, "record": {"engine": "rapidocr", "page": page,
                             "blocks": [{"text": text, "confidence": .99}]}}]}

    def test_monitor_filters_before_recent_limit(self):
        from datetime import timedelta
        from pipeline.ocr_monitoring import monitor_filters

        old = timezone.now() - timedelta(hours=8)
        WorkItem.objects.create(kind="ocr.deep", queue="ocr_deep", deduplication_key="monitor-old",
                                status="DEAD", created_at=old, payload={"message_id": self.mail.pk,
                                "ocr_configuration": {"provider": "rapidocr"}})
        WorkItem.objects.bulk_create([
            WorkItem(kind="ocr.complete", queue="ocr", deduplication_key=f"monitor-{i}",
                     payload={"message_id": self.mail.pk, "ocr_configuration": {"provider": "tesseract"}})
            for i in range(51)
        ])
        filters = monitor_filters({"ocr_kind": "ocr.deep", "ocr_status": "DEAD",
                                    "ocr_period": "24", "ocr_engine": "rapidocr"})
        row, = recent_attachments(filters)
        self.assertEqual((row["job_kind"], row["job_status"], row["job_created"]), ("Фоновый OCR", "DEAD", old))
        self.assertEqual(recent_attachments(filters | {"ocr_period": "1"}), [])
        self.assertEqual(recent_attachments(filters | {"ocr_engine": "tesseract"}), [])
        self.assertEqual(monitor_filters({"ocr_period": "invalid"})["ocr_period"], "all")

    def test_fast_finishes_with_sample_and_preserves_partial_coverage(self):
        enqueue_initial(self.upstream, defaults() | {"mode": "fast"})
        job = WorkItem.objects.get(kind="ocr.complete")
        pages = []

        def parser(*args, options, **kwargs):
            if options["target"] is None:
                return self.plan
            page = options["target"][1]
            pages.append(page)
            return self.result(page)

        self.run_ocr(job, parser)
        self.assertEqual(pages, sampled_pages(11, "fast"))
        self.assertEqual(self.row.status, "ANALYZED")
        self.assertEqual(self.row.details["ocr_state"], "sampled")
        self.assertFalse(job.output["needs_deep"])

    def test_cached_results_skip_parser_and_keep_attachment_offsets(self):
        enqueue_initial(self.upstream, defaults() | {"mode": "fast"})
        job = WorkItem.objects.get(kind="ocr.complete")
        def key(kind, revision, inputs):
            return ("ocr", inputs[3])
        def cached(key):
            _, target = key
            return self.plan if target is None else self.result(target[1])
        with patch("pipeline.ocr.result_cache.key", side_effect=key), patch("pipeline.ocr.result_cache.get", side_effect=cached):
            self.run_ocr(job, lambda *args, **kwargs: self.fail("cached page called parser"))
        self.assertEqual(self.row.status, "ANALYZED")
        self.assertTrue(all(p["cached"] for p in self.row.details["ocr_progress"]["pages"].values()))
        self.assertIn("ocr-1", self.row.text)
        self.assertIn("ocr-11", self.row.text)
        requests = 1 + len(sampled_pages(11, "fast"))
        self.assertEqual(cache_statistics({"ocr_status": "DONE"}), {
            "tracked": 1, "ocr_cache_requests": requests, "ocr_cache_hits": requests,
            "ocr_cache_misses": 0, "ocr_parser_calls": 0, "percent": 100.0,
        })
        self.assertEqual(cache_statistics({"ocr_status": "DEAD"})["tracked"], 0)

    def test_equal_pixels_with_different_metadata_reuse_ocr_page(self):
        from hashlib import sha256
        from io import BytesIO
        from time import monotonic

        from PIL import Image, PngImagePlugin

        from app.ocr_pages import run
        from pipeline.ocr import process_attachment
        from pipeline.test_attachment_cache import MemoryRedis
        from records.models import Blob

        calls = []

        def parser(operation, data, name, *, options, **kwargs):
            calls.append((name, options["target"]))
            return run(data, name, options) if options["target"] is None else self.result(1)

        image = Image.new("RGB", (90, 40), "white")
        image.paste("black", (20, 7, 42, 30))
        redis = MemoryRedis()
        rows = []
        with patch.dict("os.environ", {"MICE_OCR_CACHE_REVISION": "pixel-test"}), patch(
            "pipeline.ocr.call", side_effect=parser
        ):
            for label, backend in (("original", redis), ("renamed", redis), ("db-fallback", OSError)):
                metadata = PngImagePlugin.PngInfo()
                metadata.add_text("Comment", label)
                stream = BytesIO()
                image.save(stream, format="PNG", pnginfo=metadata)
                data = stream.getvalue()
                blob = Blob.objects.create(sha=sha256(data).hexdigest(), data=data, size=len(data))
                mail = accept(f"Subject: {label}\r\n\r\nbody".encode(), "upload", label, "test.eml").message
                row = Attachment.objects.create(message=mail, blob_sha_ref=blob, name=f"{label}.png", mime="image/png",
                    status="PARTIAL", details={"ocr_required": True})
                job = WorkItem.objects.create(kind="ocr.complete", queue="ocr", deduplication_key=f"pixel:{label}")
                with patch("records.result_cache.redis_request", side_effect=backend):
                    self.assertEqual(process_attachment(claim(job.pk, label), row, defaults(), monotonic() + 100, False),
                                     (False, 0))
                row.refresh_from_db()
                rows.append(row)
        self.assertEqual(calls, [("original.png", None), ("original.png", (0, 1)),
                                 ("renamed.png", None), ("db-fallback.png", None)])
        self.assertEqual(len({row.blob_sha_ref_id for row in rows}), 3)
        self.assertEqual(len({row.pixel_sha256 for row in rows}), 1)
        self.assertEqual(len({row.details["ocr_progress"]["image_page_key"] for row in rows}), 1)
        self.assertEqual([row.text for row in rows], ["ocr-1"] * 3)

    def test_timeout_keeps_successes_and_adaptive_background_revisits_only_missing_pages(self):
        enqueue_initial(self.upstream, defaults() | {"page_attempts": 2})
        foreground = WorkItem.objects.get(kind="ocr.complete")
        timed_out = ParserUnavailable("ocr_page", "ocr-parser", "sandbox_timeout", 504)

        def parser(*args, options, **kwargs):
            if options["target"] is None:
                return self.plan
            page = options["target"][1]
            if page == 4:
                raise timed_out
            return self.result(page)

        self.run_ocr(foreground, parser)
        self.assertIn("ocr-1", self.row.text)
        self.assertTrue(foreground.output["needs_deep"])
        self.assertEqual(self.row.details["ocr_progress"]["pages"]["0:4"]["state"], "retry")
        self.assertFalse(WorkItem.objects.filter(kind="detection.detect").exists())
        deep = WorkItem.objects.get(kind="ocr.deep")
        pages = []

        def remaining(*args, options, background, **kwargs):
            self.assertTrue(background)
            pages.append(options["target"][1])
            return parser(*args, options=options, **kwargs)

        self.run_ocr(deep, remaining)
        self.assertEqual(set(pages), set(sampled_pages(11)[1:]))
        self.assertEqual(deep.status, "DEAD")
        self.assertTrue(WorkItem.objects.filter(kind="detection.detect", payload__ocr_job_id=str(deep.pk)).exists())
        self.assertEqual(self.row.status, "PARTIAL")
        self.assertEqual(self.row.details["ocr_progress"]["pages"]["0:4"]["attempts"], 2)
        monitor = recent_attachments()[0]
        self.assertEqual((monitor["done"], monitor["total"]), (4, 11))
        self.assertIn("sandbox_timeout", [failure["reason"] for failure in monitor["failures"]])
        self.assertTrue(self.row.text.startswith("native\nocr-1\n"))
        for record in self.row.details["ocr"]:
            self.assertEqual(self.row.text[record["text_start"]:record["text_end"]], record["blocks"][0]["text"])
        self.assertEqual(bytes(self.mail.original_sha_ref.data), b"Subject: OCR\r\n\r\nbody")

        WorkItem.objects.filter(kind="detection.detect", payload__message_id=self.mail.pk).update(status="DONE")
        retry(deep.pk)
        self.run_ocr(deep, lambda *args, options, **kwargs: self.result(options["target"][1]))
        self.assertEqual((deep.status, self.row.status), ("DONE", "ANALYZED"))
        self.assertEqual(len(self.row.details["ocr"]), 5)
        self.assertEqual(self.row.details["ocr_state"], "sampled")

    def test_adaptive_background_pressure_has_bounded_backoff(self):
        enqueue_initial(self.upstream, defaults())
        foreground = WorkItem.objects.get(kind="ocr.complete")
        self.run_ocr(foreground, lambda *args, options, **kwargs: self.plan if options["target"] is None
                     else self.result(options["target"][1]))
        self.assertFalse(foreground.output["needs_deep"])
        self.assertEqual(self.row.details["ocr_state"], "sampled")
        progress = self.row.details["ocr_progress"]
        del progress["pages"]["0:11"]
        progress.pop("sampled")
        self.row.save(update_fields=["details"])
        enqueue_deep(foreground)
        deep = WorkItem.objects.get(kind="ocr.deep")
        def busy(*args, **kwargs):
            raise ParserUnavailable("ocr_page", "ocr-parser", "busy", 503)
        self.run_ocr(deep, busy)
        self.assertEqual(deep.status, "PENDING")
        progress = self.row.details["ocr_progress"]
        progress["background_wait_started"] = timezone.now().timestamp() - 901
        self.row.details["ocr_progress"] = progress
        self.row.save(update_fields=["details"])
        WorkItem.objects.filter(pk=deep.pk).update(available_at=timezone.now())
        self.run_ocr(deep, busy)
        self.assertEqual(deep.status, "DEAD")
        self.assertEqual(self.row.details["ocr_progress"]["error"], "background_wait_budget_exceeded")

    def test_full_runs_in_deep_queue_and_bounds_service_outage(self):
        enqueue_initial(self.upstream, defaults() | {"mode": "full", "service_attempts": 2})
        job = WorkItem.objects.get(kind="ocr.deep")
        self.assertEqual(job.queue, "ocr_deep")

        def unavailable(*args, **kwargs):
            raise ParserUnavailable("ocr_page", "ocr-parser", "busy", 503)

        self.run_ocr(job, unavailable)
        self.assertEqual(job.status, "PENDING")
        self.assertEqual(self.row.details["ocr_progress"]["service_attempts"], 1)
        WorkItem.objects.filter(pk=job.pk).update(available_at=timezone.now())
        self.run_ocr(job, unavailable)
        self.assertEqual(job.status, "DEAD")
        self.assertEqual(self.row.details["ocr_progress"]["error"], "busy")
        self.assertEqual(self.row.details["ocr_progress"]["pages"], {})

    def test_transport_timeout_is_retried_with_adaptive_limits(self):
        enqueue_initial(self.upstream, defaults())
        job = WorkItem.objects.get(kind="ocr.complete")
        def timeout(*args, options, **kwargs):
            if options["target"] is None:
                return self.plan
            raise ParserUnavailable("ocr_page", "ocr-parser", "timeout")
        self.run_ocr(job, timeout)
        self.assertEqual(self.row.details["ocr_progress"]["pages"]["0:1"]["state"], "retry")
        enqueue_deep(job)
        deep = WorkItem.objects.get(kind="ocr.deep")
        def resumed(*args, options, page_seconds, **kwargs):
            if options["target"] == (0, 1):
                self.assertEqual(page_seconds, 60)
            return self.result(options["target"][1])
        self.run_ocr(deep, resumed)
        self.assertEqual(deep.status, "DONE")

    def test_old_provider_snapshot_and_long_page_window_finish(self):
        enqueue_initial(self.upstream, defaults() | {"provider": "paddleocr", "mode": "full", "page_seconds": 120})
        job = WorkItem.objects.get(kind="ocr.deep")
        self.run_ocr(job, lambda *args, options, **kwargs: self.plan if options["target"] is None
                     else self.result(options["target"][1]))
        self.assertEqual(job.status, "DONE")
        self.assertEqual(self.row.details["ocr_progress"]["done"], 11)

    def test_terminal_failure_does_not_enqueue_useless_background_work(self):
        enqueue_initial(self.upstream, defaults() | {"page_attempts": 1})
        job = WorkItem.objects.get(kind="ocr.complete")
        self.run_ocr(job, lambda *args, **kwargs: {"error": "raster_limit"})
        self.assertFalse(job.output["needs_deep"])

    def test_cache_is_rechecked_under_lease_and_released_after_checkpoint(self):
        from pipeline.ocr import process_attachment
        import time
        enqueue_initial(self.upstream, defaults())
        job = claim(WorkItem.objects.get(kind="ocr.complete").pk, "test")
        self.row.details["ocr_progress"] = {"documents": [{"pages": 1, "required": None}],
            "pages": {}, "spent": 0, "plan_attempts": 0, "service_attempts": 0}
        def release(key, token):
            stored = Attachment.objects.get(pk=self.row.pk)
            self.assertEqual(stored.details["ocr_progress"]["pages"]["0:1"]["state"], "done")
        with patch("pipeline.ocr.result_cache.key", return_value="key"), patch(
                "pipeline.ocr.result_cache.get", side_effect=[None, self.result(1)]), patch(
                "pipeline.ocr.result_cache.reserve", return_value="owner"), patch(
                "pipeline.ocr.result_cache.release", side_effect=release) as released, patch(
                "pipeline.ocr.call") as parser:
            self.assertEqual(process_attachment(job, self.row, defaults(), time.monotonic()+100, False), (False, 0))
        parser.assert_not_called()
        released.assert_called_once_with("key", "owner")
        job.refresh_from_db()
        self.assertEqual(job.output, {"ocr_cache_requests": 1, "ocr_cache_hits": 1,
                                     "ocr_cache_misses": 0, "ocr_parser_calls": 0})


class BulkRetryTests(TestCase):
    def test_selected_retry_restores_dead_and_cancelled(self):
        from identity.models import User

        user = User.objects.create_superuser("ocr-admin", "test-password")
        self.client.force_login(user)
        session = self.client.session
        session["mice_access_version"] = user.access_version
        session.save()
        jobs = [WorkItem.objects.create(kind="extraction.extract", queue="extraction", deduplication_key=f"test:{status}",
                                        status=status) for status in ("DEAD", "CANCELLED")]
        response = self.client.post("/api/jobs/retry-dead", {"scope": "selected",
                                                           "job_ids": [str(job.pk) for job in jobs]})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.client.session["job_retry_result"], {"restored": 2, "skipped": 0})
        for job in jobs:
            job.refresh_from_db()
            self.assertEqual(job.status, "PENDING")
            self.assertEqual(job.dispatches.count(), 1)


@override_settings(MICE_UNIFIED_ANALYSIS_ENABLED=False, MICE_OCR_ENABLED=True)
class NativeFirstTests(TestCase):
    def test_legacy_pipeline_publishes_native_analysis_before_enqueuing_ocr(self):
        from pipeline.detection import detect
        from pipeline.extraction import extract
        from pipeline.ingestion import parse

        record = accept(b"Subject: OCR\r\n\r\nbody", "upload", "ocr-legacy-test", "test.eml")
        with patch("pipeline.parser_client.call", return_value={
            "subject": "OCR", "sender": "", "recipients": [], "headers": {},
            "text": "body", "attachments": [("scan.pdf", "application/pdf", b"%PDF-test")],
        }):
            parse(claim(WorkItem.objects.get(kind="ingestion.parse").pk, "test"))
        with patch("pipeline.extraction.call", return_value={
            "text": "native", "status": "PARTIAL", "details": {"ocr_required": True},
        }):
            extract(claim(WorkItem.objects.get(kind="extraction.extract").pk, "test"))
        self.assertFalse(WorkItem.objects.filter(kind="ocr.complete").exists())
        detection = WorkItem.objects.get(kind="detection.detect")
        with (
            patch("pipeline.detection.configuration", return_value={"groups": [], "settings": {"detectors": {
                "antivirus": False, "static_files": False, "secrets": False,
            }}}),
            patch("pipeline.detection.call", return_value={"findings": [], "version": "test"}),
        ):
            detect(claim(detection.pk, "test"))
        record.message.refresh_from_db()
        self.assertEqual((record.message.status, record.message.content.text), ("PARTIAL", "body\nnative"))
        self.assertEqual(WorkItem.objects.get(kind="ocr.complete").status, "PENDING")


class ResultCacheTests(SimpleTestCase):
    def test_revision_and_inputs_invalidate_signed_cache(self):
        from records import result_cache
        with patch.dict("os.environ", {"MICE_ATTACHMENT_CACHE_ENABLED": "true"}):
            first = result_cache.key("ocr", "r1", ["blob", 1])
            self.assertIsNotNone(first)
            self.assertNotEqual(first, result_cache.key("ocr", "r2", ["blob", 1]))
            self.assertNotEqual(first, result_cache.key("ocr", "r1", ["blob", 2]))
            self.assertIsNone(result_cache.key("ocr", "", ["blob", 1]))
        value = {"regions": [{"text": "synthetic"}]}
        with patch("records.result_cache.redis_request") as redis:
            result_cache.put(first, value)
            encoded = redis.call_args.args[3]
            redis.return_value = encoded.encode("ascii")
            self.assertEqual(result_cache.get(first), value)
            self.assertIsNone(result_cache.get(first + "x"))
            redis.side_effect = OSError("Redis down")
            self.assertIsNone(result_cache.get(first))

    def test_only_lease_owner_releases_and_outage_does_not_skip_ocr(self):
        from records import result_cache
        with patch("records.result_cache.redis_request", return_value=b"OK") as redis:
            token = result_cache.reserve("image", 60)
            self.assertTrue(token)
            redis.return_value = None
            self.assertIs(result_cache.reserve("image", 60), False)
            result_cache.release("image", token)
            self.assertEqual(redis.call_args.args[-2:], ("image:lease", token))
            redis.side_effect = OSError()
            self.assertIsNone(result_cache.reserve("image", 60))

    def test_single_frame_reuses_only_ocr_regions(self):
        from pipeline.ocr import saved_image
        row = Attachment(name="renamed.png", blob_sha_ref_id="a" * 64)
        previous = {"text": "old\nlogo", "details": {
            "ocr_progress": {"documents": [{"pages": 1, "required": None}], "pages": {"0:1": {"state": "done"}}},
            "ocr": [{"document": 0, "text_start": 4, "text_end": 8}],
        }}
        with patch("pipeline.ocr.Attachment.objects.filter") as query:
            query.return_value.exclude.return_value.values.return_value.first.return_value = previous
            result = saved_image(row, "signed-key", (0, 1))
            self.assertEqual(result["regions"][0]["text"], "logo")
            self.assertEqual(query.call_args.kwargs["blob_sha_ref_id"], row.blob_sha_ref_id)
            previous["details"]["ocr_progress"]["documents"][0]["pages"] = 2
            self.assertIsNone(saved_image(row, "signed-key", (0, 1)))
