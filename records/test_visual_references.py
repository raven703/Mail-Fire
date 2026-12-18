from types import SimpleNamespace
from unittest.mock import patch

from django.test import TestCase
from django.template.loader import get_template
from pgvector.django import CosineDistance

from pipeline.visual_detection import analyze_message, compare_attachment, needed, references, visual_category
from records.models import Attachment, Blob, Content, Message, Reference, VisualIndex, VisualRegion
from records.references import prepare_reference
from app.document_templates import TEMPLATES
from app.visual_vectors import MODEL


class VisualReferenceTests(TestCase):
    def test_classifier_error_does_not_discard_dino_or_next_attachment(self):
        blob = Blob.objects.create(sha='9'*64, data=b'x', size=1)
        message = Message.objects.create(original_sha_ref=blob, format='eml')
        for name in ('first.png', 'second.png'):
            Attachment.objects.create(message=message, blob_sha_ref=blob, name=name)
        rule = {'id': 'doc', 'kind': 'visual', 'config': {'method': 'russian_docs',
                'doc_types': ['passport_ru'], 'min_similarity': .2}}
        snapshot = {'settings': {'visual_detection': {'index_all': True}},
                    'groups': [{'category': {'id': 'RU_PASSPORT'}, 'rules': [rule]}]}
        with patch('pipeline.visual_detection.ensure_index', return_value=SimpleNamespace(errors=[])), patch(
                'pipeline.visual_detection.compare_attachment', return_value=([{'method': 'dino'}], [])), patch(
                'pipeline.visual_detection.classify_attachment', side_effect=[ValueError('bad model'),
                    ([{'method': 'russian_docs'}], [])]) as classifier:
            hits, errors, count = analyze_message(message, snapshot)
        self.assertEqual((len(hits), len(errors), count, classifier.call_count), (3, 1, 2, 2))
        self.assertEqual(errors[0]['method'], 'russian_docs')

    def test_builtin_template_without_sample(self):
        kind = next(iter(TEMPLATES))
        prepared = prepare_reference(b"", "", kind, None)
        self.assertIn("document_template", prepared["fingerprint"])

    def test_template_upload_close_retains_selected_tab(self):
        from django.urls import reverse
        from identity.models import User
        actor = User.objects.create_user("template-tab-admin", role="admin", originals=True)
        self.client.force_login(actor)
        session = self.client.session
        session["mice_access_version"] = actor.access_version
        session.save()
        url = reverse("references-page")
        for tab in ("templates", "fingerprint", "semantic"):
            with self.subTest(tab=tab):
                response = self.client.get(url + "?tab=" + tab + "&new=1")
                self.assertContains(response, 'data-close-url="' + url + '?tab=' + tab + '"')

    def test_visual_schedule_independent_of_text_semantic_gate(self):
        import os
        from pipeline.visual_detection import schedule
        rule = {"id": "classifier", "kind": "visual", "config": {"method": "russian_docs", "doc_types": ["passport_ru"]}}
        snapshot = {"groups": [{"category": {"id": "RU_PASSPORT"}, "rules": [rule]}]}
        message = SimpleNamespace(pk="mail", content_id="content", content=SimpleNamespace(analysis={"configuration_snapshot": snapshot}))
        with patch.dict(os.environ, {"MICE_SEMANTIC_INFERENCE_ENABLED": "false"}), patch(
                "pipeline.visual_detection.Attachment.objects") as attachments, patch(
                "pipeline.visual_detection.enqueue", return_value="queued") as enqueue:
            attachments.filter.return_value.values_list.return_value = [("passport.png", "image/png")]
            self.assertEqual(schedule(message, "key"), "queued")
            self.assertEqual(enqueue.call_args.args[0], "visual.detect")

    def test_russian_docs_rule_without_reference_and_disabled_gate(self):
        from pipeline.visual_detection import russian_rules
        rule = {"id": "classifier", "kind": "visual", "config": {"method": "russian_docs", "doc_types": ["passport_ru"], "min_similarity": .2}}
        snapshot = {"groups": [{"category": {"id": "RU_PASSPORT"}, "rules": [rule]}], "settings": {}}
        self.assertTrue(needed(snapshot))
        self.assertEqual(russian_rules(snapshot), [rule])
        self.assertEqual(references(snapshot), {})
        self.assertFalse(needed({**snapshot, "settings": {"visual_detection": {"enabled": False}}}))
        self.assertFalse(needed({**snapshot, "settings": {"detectors": {"visual": False}}}))

    def test_russian_docs_and_dino_do_not_double_count_passport(self):
        from app.evidence import evidence_count, object_count
        base = {"category": "RU_PASSPORT", "source": "visual-reference", "document_id": "doc"}
        a = {**base, "visual": {"page_index": 0, "part": "", "box": [0., 0., 1., 1.], "method": "russian_docs"}}
        b = {**base, "visual": {"page_index": 0, "part": "", "box": [0., 0., .3, .3]}}
        self.assertEqual(evidence_count([a, b]), 2)
        self.assertEqual(object_count([a, b]), 1)
        c = {**base, "visual": {"page_index": 0, "part": "", "box": [.6, .6, .9, .9]}}
        self.assertEqual(evidence_count([a, b, c]), 3)
        self.assertEqual(object_count([a, b, c]), 2)

    def test_independent_archive_switch(self):
        self.assertTrue(needed({"settings": {"visual_detection": {"enabled": False, "index_all": True}}}))
        self.assertFalse(needed({}))

    def test_visual_passport_uses_native_category_and_preserves_evidence(self):
        from app.evidence import evidence_count
        from policy_engine.rules import policy_matches
        blob = Blob.objects.create(sha="1"*64, data=b"x", size=1)
        message = Message.objects.create(original_sha_ref=blob, format="EML")
        attachment = Attachment.objects.create(message=message, blob_sha_ref=blob, name="scan.png")
        spec = {"kind": "passport_ru", "method": "vector", "threshold": .85, "enabled": True}
        ref = Reference.objects.create(name="Passport sample", blob_sha_ref=blob, text="",
                                       fingerprint={"visual_template": spec})
        ref_index = VisualIndex.objects.create(reference=ref, source_sha=blob.sha, model=MODEL, complete=True)
        index = VisualIndex.objects.create(attachment=attachment, source_sha=blob.sha, model=MODEL, complete=True)
        vector = [1.] + [0.]*383
        for item in (index, ref_index):
            VisualRegion.objects.create(index=item, page=1, page_index=0, box=[0,0,1,1], embedding=vector)
        rule = {'id': 'visual-rule', 'kind': 'visual', 'title': 'Passport', 'risk': 75,
                'config': {'reference_ids': [ref.pk], 'min_similarity': .85, 'method': 'vector'}}
        snapshot = {'settings': {}, 'groups': [{'category': {'id': 'RU_PASSPORT', 'name': 'Паспорт',
                    'mode': 'builtin', 'unified_rules': True, 'combination': {'groups': [
                        {'title': 'Обнаружение', 'role': 'neural', 'mode': 'any', 'scope': 'document', 'rules': ['visual-rule']}] }},
                    'rules': [rule]}], "references": [{"id": ref.pk, "fingerprint": ref.fingerprint}]}
        self.assertTrue(needed(snapshot))
        self.assertFalse(needed({**snapshot, "inactive_categories": ["RU_PASSPORT"]}))
        self.assertFalse(needed({**snapshot, "settings": {"detectors": {"visual": False}}}))
        self.assertFalse(needed({**snapshot, "settings": {"visual_detection": {"enabled": False}}}))
        hits, errors = compare_attachment(attachment, index, references(snapshot), {ref.pk: ref_index})
        self.assertEqual(errors, [])
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]['category'], 'VISUAL_CANDIDATE')
        from pipeline.grouped_detection import analyze
        with patch('pipeline.grouped_detection.ml_models', return_value={}):
            hits = analyze([(attachment.pk, attachment.name, '')], snapshot, hits)['findings']
        self.assertEqual((hits[0]["category"], hits[0]["source"]), ("RU_PASSPORT", "visual-reference"))
        self.assertEqual(visual_category({"kind": "document"}), "REFERENCE_DOCUMENT")
        self.assertIn("visual", hits[0])
        self.assertEqual(len(policy_matches(hits, {"categories": ["RU_PASSPORT"]})), 1)
        text_hit = {"category": "RU_PASSPORT", "source": "document-template",
                    "rule_id": "text", "risk": 75, "document_id": attachment.pk,
                    "start": 0, "end": 0, "excerpt": "passport"}
        second = {**hits[0], "rule_id": "another-reference", "reference_id": "another-reference"}
        evidence = [text_hit, hits[0], second]
        self.assertEqual(evidence_count(evidence), 2)
        self.assertEqual(evidence_count([hits[0], second]), 1)
        self.assertEqual(len(policy_matches(evidence, {"categories": ["RU_PASSPORT"]})), 3)
        self.assertFalse(policy_matches(evidence, {"categories": ["RU_PASSPORT"], "min_count": 2}))

        from pipeline.services import claim
        from policy_engine.service import evaluate, request_evaluation
        from records.models import Incident, MailEvent, Policy
        message.content = Content.objects.create(normalized_sha="2"*64, text="passport",
                                                  analysis={"findings": evidence})
        message.status = "ANALYZED"
        message.save(update_fields=["content", "status"])
        MailEvent.objects.create(message=message, source="test", source_key="visual-passport")
        Policy.objects.create(name="Passport policy", conditions={"categories": ["RU_PASSPORT"]})
        for request_id in ("visual-passport-initial", "visual-passport-repeat"):
            job = request_evaluation(message.pk, request_id)
            evaluate(claim(job.pk, "test"))
            self.assertEqual(Incident.objects.filter(message=message).count(), 1)
            incident = Incident.objects.get(message=message)
            self.assertEqual(len(incident.findings), 3)
            self.assertEqual({hit["category"] for hit in incident.findings}, {"RU_PASSPORT"})
            self.assertEqual(evidence_count(incident.findings), 2)
            self.assertTrue(all(h['object_count_uncertain'] for h in incident.findings))

    def test_reference_form_requires_explicit_type(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        from records.visual_references import VisualReferenceForm
        values = {"name": "Passport", "page": 1, "method": "vector", "threshold": .85, "enabled": "on"}
        file = SimpleUploadedFile("sample.png", b"sample")
        form = VisualReferenceForm(values, {"file": file})
        self.assertFalse(form.is_valid())
        self.assertIn("kind", form.errors)
        form = VisualReferenceForm({**values, "kind": "passport_ru"}, {"file": file})
        self.assertTrue(form.is_valid(), form.errors)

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
        for name in ("records/references.html", "records/visual_references.html", "records/_visual_sample_preview.html", "records/_evidence_category_body.html", "records/_reference_tabs.html", "records/detectors.html"):
            get_template(name)

    def test_match_and_failure_do_not_skip_remaining_attachments(self):
        blob = Blob.objects.create(sha="c"*64, data=b"x", size=1)
        message = Message.objects.create(original_sha_ref=blob, format="eml")
        for name in ("first.pdf", "second.png"):
            Attachment.objects.create(message=message, blob_sha_ref=blob, name=name)
        with patch("pipeline.visual_detection.ensure_index", return_value=SimpleNamespace(errors=[])), patch(
                "pipeline.visual_detection.compare_attachment", side_effect=[([{"source":"visual-reference"}], []), ([], [])]) as compare:
            hits, errors, count = analyze_message(message, {})
        self.assertEqual((len(hits), len(errors), count, compare.call_count), (1, 0, 2, 2))
        with patch("pipeline.visual_detection.ensure_index", side_effect=[ValueError("bad image"), SimpleNamespace(errors=[])]) as ensure:
            hits, errors, count = analyze_message(message, {})
        self.assertEqual((len(errors), count, ensure.call_count), (1, 1, 2))

    def test_visual_failure_preserves_text_evidence_and_routes_onward(self):
        from pipeline.visual_detection import persist
        blob = Blob.objects.create(sha="d"*64, data=b"x", size=1)
        content = Content.objects.create(normalized_sha="e"*64, text="OCR text retained", analysis={
            "analysis_generation":"visual-test", "configuration_snapshot":{},
            "findings":[{"source":"keywords"}], "attachment_ocr":{"retained":True}})
        message = Message.objects.create(original_sha_ref=blob, content=content, format="eml", status="ANALYZED")
        job = SimpleNamespace(pk="visual-test", payload={"message_id":message.pk,"content_id":content.pk})
        with patch("pipeline.inference.route") as route:
            persist(job, [], [{"engine":"visual","error":"failed"}], 0, terminal=True)
        message.refresh_from_db()
        self.assertEqual(message.status, "PARTIAL")
        self.assertEqual(message.content.text, content.text)
        self.assertEqual(message.content.analysis["findings"], content.analysis["findings"])
        self.assertEqual(message.content.analysis["attachment_ocr"], {"retained":True})
        self.assertTrue(route.call_args.kwargs["after_visual"])

    def test_visual_route_then_other_detectors(self):
        from pipeline.inference import route
        message = SimpleNamespace(pk="mail", content_id="content", content=SimpleNamespace(analysis={
            "configuration_snapshot":{"groups":[{}]}}))
        with patch("pipeline.visual_detection.schedule", return_value="visual-job") as visual, patch(
                "pipeline.inference.enabled", return_value=False), patch("app.rule_groups.grouped", return_value=True), patch(
                "pipeline.grouped_detection.worker_kind", return_value="neural.grouped"), patch(
                "pipeline.inference.enqueue") as enqueue, patch("policy_engine.service.request_evaluation") as evaluate:
            self.assertEqual(route(message, "start"), "visual-job")
            enqueue.assert_not_called()
            route(message, "next", after_visual=True)
            self.assertEqual(visual.call_count, 1)
            self.assertEqual(enqueue.call_args.args[0], "neural.grouped")
            evaluate.assert_not_called()  # Group decision must precede policy evaluation.

    def test_images_and_search_results_require_originals_and_ownership(self):
        from django.urls import reverse
        from identity.models import User
        from pipeline.models import WorkItem
        actor = User.objects.create_user("visual-reader", role="admin", originals=True)
        other = User.objects.create_user("visual-other", role="admin", originals=True)
        self.client.force_login(actor)
        session = self.client.session
        session["mice_access_version"] = actor.access_version
        session.save()
        job = WorkItem.objects.create(kind="visual.search", queue="semantic", status="DONE",
            deduplication_key="visual-private", payload={"actor":str(other.pk)}, output={"items":[]})
        response = self.client.get(reverse("visual-references") + "?tab=search&job=" + str(job.pk))
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.context["job"])
        actor.originals = False
        actor.save()
        self.assertEqual(self.client.get(reverse("visual-references")).status_code, 403)
        self.assertEqual(self.client.get(reverse("visual-reference-image", args=["missing"])).status_code, 403)
        self.assertEqual(self.client.post(reverse("visual-preview")).status_code, 403)

    def test_reference_crop_edit_preserves_identity_and_reindexes(self):
        import hashlib
        import json
        from django.urls import reverse
        from identity.models import User
        from django.core.files.uploadedfile import SimpleUploadedFile
        from pipeline.models import WorkItem

        actor = User.objects.create_user("visual-crop-admin", role="admin", originals=True)
        self.client.force_login(actor)
        session = self.client.session
        session["mice_access_version"] = actor.access_version
        session.save()
        url = reverse("visual-references") + "?tab=visual"
        values = {"name":"Passport","kind":"passport_ru","method":"vector",
                  "threshold":.85,"enabled":"on","page":1}
        full, first, second = b"\xff\xd8full", b"\xff\xd8first", b"\xff\xd8second"
        with patch("records.visual_references.raster", side_effect=[(full,{}),(first,{})]) as raster:
            response = self.client.post(url, {**values,"action":"create",
                "crop":json.dumps([.1,.1,.6,.6]),"file":SimpleUploadedFile("sample.png",b"sample")})
            self.assertEqual(response.status_code,302)
            self.assertEqual(raster.call_args.args[0], full)
        ref = Reference.objects.get(name="Passport")
        self.assertEqual(bytes(ref.visual_source.data), full)
        self.assertEqual(bytes(ref.blob_sha_ref.data), first)
        image_url = reverse("visual-reference-image", args=[ref.pk])
        self.assertEqual(self.client.get(image_url+"?source=1").content, full)
        self.assertEqual(self.client.get(image_url).content, first)
        self.assertContains(self.client.get(url+"&edit="+ref.pk), "data-visual-source-url")
        index = VisualIndex.objects.create(reference=ref,source_sha=ref.blob_sha_ref_id,model=MODEL,complete=True)
        edit = {**values,"action":"edit","reference_id":ref.pk}
        new_crop = [.2,.2,.9,.9]
        with patch("records.visual_references.raster", return_value=(second,{})) as raster:
            response = self.client.post(url,{**edit,"crop":json.dumps(new_crop)})
            self.assertEqual(response.status_code,302)
            raster.assert_called_once_with(full,"reference.jpg",1,new_crop,"image/jpeg")
        ref.refresh_from_db()
        self.assertEqual(ref.fingerprint["visual_crop"], new_crop)
        self.assertEqual(ref.blob_sha_ref_id, hashlib.sha256(second).hexdigest())
        self.assertFalse(VisualIndex.objects.filter(pk=index.pk).exists())
        self.assertEqual(WorkItem.objects.filter(kind="visual.reference",payload__reference_id=ref.pk).count(),2)
        with patch("records.visual_references.raster") as raster:
            response=self.client.post(url,{**edit,"name":"Renamed","crop":json.dumps(new_crop)})
            self.assertEqual(response.status_code,302)
            raster.assert_not_called()
        self.assertEqual(WorkItem.objects.filter(kind="visual.reference",payload__reference_id=ref.pk).count(),2)
        with patch("records.visual_references.raster",side_effect=ValueError("Invalid crop")):
            response=self.client.post(url,{**edit,"crop":json.dumps([0,0,.1,.1])})
            self.assertEqual(response.status_code,400)
        ref.refresh_from_db()
        self.assertEqual(ref.fingerprint["visual_crop"],new_crop)
        self.assertEqual(bytes(ref.blob_sha_ref.data),second)
        response=self.client.post(url,{**edit,"crop":""})
        self.assertEqual(response.status_code,302)
        ref.refresh_from_db()
        self.assertEqual(ref.blob_sha_ref_id,ref.visual_source_id)
        self.assertIsNone(ref.fingerprint["visual_crop"])

    def test_legacy_reference_requires_new_source_for_recrop(self):
        from django.urls import reverse
        from identity.models import User
        from django.core.files.uploadedfile import SimpleUploadedFile
        actor=User.objects.create_user("visual-legacy-admin",role="admin", originals=True)
        self.client.force_login(actor)
        session=self.client.session
        session["mice_access_version"]=actor.access_version
        session.save()
        spec={"kind":"stamp","method":"vector","threshold":.85,"enabled":True}
        blob=Blob.objects.create(sha="e"*64,data=b"\xff\xd8old",size=5)
        ref=Reference.objects.create(blob_sha_ref=blob,name="Old",text="",fingerprint={"visual_template":spec})
        url=reverse("visual-references")+"?tab=visual"
        image_url=reverse("visual-reference-image",args=[ref.pk])
        self.assertEqual(self.client.get(image_url+"?source=1").status_code,404)
        edit={**spec,"action":"edit","reference_id":ref.pk,"name":"Old","page":1}
        self.assertEqual(self.client.post(url,{**edit,"crop":""}).status_code,302)
        self.assertEqual(self.client.post(url,{**edit,"crop":"[0,0,0.5,0.5]"}).status_code,400)
        ref.refresh_from_db()
        self.assertIsNone(ref.visual_source_id)
        self.assertEqual(ref.blob_sha_ref_id,blob.sha)
        with patch("records.visual_references.raster",side_effect=[(b"\xff\xd8newfull",{}),(b"\xff\xd8newcrop",{})]):
            response=self.client.post(url,{**edit,"crop":"[0,0,0.5,0.5]",
                "file":SimpleUploadedFile("new.png",b"new")})
        self.assertEqual(response.status_code,302)
        ref.refresh_from_db()
        self.assertEqual(bytes(ref.visual_source.data),b"\xff\xd8newfull")
        self.assertEqual(bytes(ref.blob_sha_ref.data),b"\xff\xd8newcrop")

    def test_parser_busy_defers_visual_job_and_retries_without_partial_evidence(self):
        from django.utils import timezone
        from pipeline.models import Dispatch, WorkItem
        from pipeline.parser_errors import ParserUnavailable
        from pipeline.services import enqueue
        from pipeline.tasks import execute

        blob = Blob.objects.create(sha="f"*64, data=b"x", size=1)
        content = Content.objects.create(normalized_sha="f"*64, text="Existing OCR", analysis={
            "analysis_generation":"retry-visual", "configuration_snapshot": {},
            "findings":[{"source":"keywords"}], "engine_errors":[]})
        message = Message.objects.create(original_sha_ref=blob, content=content,
                                         format="eml", status="ANALYZED")
        Attachment.objects.create(message=message, blob_sha_ref=blob, name="scan.pdf")
        job = enqueue("visual.detect", {"message_id":message.pk,"content_id":content.pk},
                      "visual-busy-retry", max_attempts=1)
        busy = ParserUnavailable("visual_pages", "parser", "busy", 503, 5)
        with patch("pipeline.visual_detection.ensure_index", side_effect=[
                busy, SimpleNamespace(errors=[])]) as index, patch(
                "pipeline.visual_detection.compare_attachment", return_value=([], [])), patch(
                "pipeline.inference.route", return_value=SimpleNamespace(pk="next-job")) as route:
            execute.run(str(job.pk))
            job.refresh_from_db()
            message.refresh_from_db()
            self.assertEqual(job.status, WorkItem.Status.PENDING)
            self.assertEqual((job.attempts, job.deferrals), (0, 1))
            self.assertIsNone(job.token)
            self.assertGreater(job.available_at, timezone.now())
            self.assertTrue(Dispatch.objects.filter(job=job, generation=job.generation,
                                                   dead_letter=False).exists())
            self.assertEqual(message.content_id, content.pk)
            self.assertEqual(message.content.analysis["engine_errors"], [])
            route.assert_not_called()
            WorkItem.objects.filter(pk=job.pk).update(available_at=timezone.now())
            execute.run(str(job.pk))
            job.refresh_from_db()
            message.refresh_from_db()
            self.assertEqual(job.status, WorkItem.Status.DONE)
            self.assertEqual((job.attempts, job.deferrals), (1, 1))
            self.assertEqual(message.content.analysis["visual_detection"]["status"], "OK")
            self.assertEqual(message.content.analysis["findings"], content.analysis["findings"])
            self.assertEqual(message.content.analysis["engine_errors"], [])
            self.assertEqual(index.call_count, 2)
            route.assert_called_once()

    def test_visual_parser_pressure_from_comparison_and_classifier_is_not_swallowed(self):
        from pipeline.parser_errors import ParserRejected, ParserUnavailable
        blob = Blob.objects.create(sha="1"*64, data=b"x", size=1)
        message = Message.objects.create(original_sha_ref=blob, format="eml")
        Attachment.objects.create(message=message, blob_sha_ref=blob, name="scan.pdf")
        for reason in ("busy", "queue_full", "transport"):
            with self.subTest(reason=reason), patch(
                    "pipeline.visual_detection.ensure_index", return_value=SimpleNamespace(errors=[])), patch(
                    "pipeline.visual_detection.compare_attachment",
                    side_effect=ParserUnavailable("visual_pages","parser",reason,503,5)):
                with self.assertRaises(ParserUnavailable):
                    analyze_message(message, {})
        rule = {"id":"doc","kind":"visual","config":{"method":"russian_docs",
                "doc_types":["passport_ru"],"min_similarity":.2}}
        snapshot = {"groups":[{"category":{"id":"RU_PASSPORT"},"rules":[rule]}]}
        with patch("pipeline.visual_detection.classify_attachment",
                   side_effect=ParserUnavailable("visual_pages","parser","busy",503,5)):
            with self.assertRaises(ParserUnavailable):
                analyze_message(message, snapshot)
        with patch("pipeline.visual_detection.ensure_index",
                   side_effect=ParserRejected("visual_pages","parser","input_rejected",422)):
            hits, errors, count = analyze_message(message, {})
        self.assertEqual((hits,count), ([],0))
        self.assertEqual(errors[0]["reason_code"], "parser_input_rejected")
