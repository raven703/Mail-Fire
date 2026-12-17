"""Targeted PostgreSQL regressions; run only against a disposable test database."""
from types import SimpleNamespace
from datetime import timedelta
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from django.db import connection
from django.http import QueryDict
from django.http import HttpResponse
from django.test import TransactionTestCase, RequestFactory
from django.utils import timezone

from pipeline.models import WorkItem
from records.list_performance import WorkspacePaginator, list_workspace
from records.messages import populate_status, with_incident_risk
from records.models import Attachment, Blob, Content, Incident, MailEvent, Message, MessageSummary
from records.workspace_summary import apply_status_filter, refresh_batch


class WorkspacePostgresTests(TransactionTestCase):
    def message(self, number=0, **kwargs):
        sha = f"{number:064x}"
        Blob.objects.get_or_create(sha=sha, defaults={"data": b"", "size": 0})
        return Message.objects.create(original_sha_ref_id=sha, format="eml", subject="Проверка",
                                      sender="sender@example.test", recipients=[], headers={}, **kwargs)

    def test_summary_source_invalidation_and_exact_fallback(self):
        row = self.message()
        self.assertEqual(refresh_batch(), 1)
        self.assertTrue(MessageSummary.objects.get(pk=row.pk).valid)
        WorkItem.objects.create(kind="analysis.analyze", queue="analysis",
                                deduplication_key="workspace-test", status="RUNNING",
                                payload={"message_id": row.pk})
        self.assertFalse(MessageSummary.objects.get(pk=row.pk).valid)
        self.assertEqual(list(apply_status_filter(Message.objects.all(), {"PROCESSING"})), [row])
        self.assertEqual(refresh_batch(), 1)
        exact = list(with_incident_risk(Message.objects.all()))
        projected = list(with_incident_risk(Message.objects.all()))
        populate_status(exact)
        populate_status(projected, use_summary=True)
        for key in ("state", "label", "kind", "reason"):
            self.assertEqual(exact[0].processing[key], projected[0].processing[key])

    def test_changed_source_cannot_publish_stale_refresh(self):
        from records.messages import populate_status as original
        row = self.message()

        def concurrent_change(rows, **kwargs):
            original(rows, **kwargs)
            def commit_change():
                try:
                    Message.objects.filter(pk=row.pk).update(status="FAILED")
                finally:
                    connection.close()
            with ThreadPoolExecutor(max_workers=1) as executor:
                executor.submit(commit_change).result(timeout=5)

        with patch("records.messages.populate_status", side_effect=concurrent_change):
            self.assertEqual(refresh_batch(), 0)
        self.assertFalse(MessageSummary.objects.get(pk=row.pk).valid)

    def test_attachment_content_and_delete_invalidate(self):
        content = Content.objects.create(normalized_sha="c" * 64, text="Текст")
        row = self.message(content_id=content.pk)
        refresh_batch()
        Content.objects.filter(pk=content.pk).update(analysis={"changed": True})
        self.assertFalse(MessageSummary.objects.get(pk=row.pk).valid)
        refresh_batch()
        attachment = Attachment.objects.create(message_id=row.pk, blob_sha_ref_id=row.original_sha_ref_id,
                                               name="тест.txt", mime="text/plain", status="EXTRACTED",
                                               text="Секретный текст")
        self.assertFalse(MessageSummary.objects.get(pk=row.pk).valid)
        refresh_batch()
        attachment.delete()
        self.assertFalse(MessageSummary.objects.get(pk=row.pk).valid)
        row.delete()
        self.assertFalse(MessageSummary.objects.filter(pk=row.pk).exists())

    def test_incident_revision_evaluation_and_linked_policy_job_invalidate(self):
        from policy_engine.models import AnalysisRevision, Evaluation
        row = self.message()
        event = MailEvent.objects.create(message=row, source='eml', source_key='workspace-event')
        refresh_batch()
        incident = Incident.objects.create(message=row, event=event, findings=[])
        self.assertFalse(MessageSummary.objects.get(pk=row.pk).valid)
        refresh_batch()
        Incident.objects.filter(pk=incident.pk).update(risk=80)
        self.assertFalse(MessageSummary.objects.get(pk=row.pk).valid)
        refresh_batch()
        revision = AnalysisRevision.objects.create(message=row, fingerprint='a' * 64,
            detector_version='test', message_status='PENDING', results={})
        self.assertFalse(MessageSummary.objects.get(pk=row.pk).valid)
        job = WorkItem.objects.create(kind='policy.evaluate', queue='policy', deduplication_key='policy-test')
        refresh_batch()
        evaluation = Evaluation.objects.create(job=job, analysis=revision, policy_revisions=[],
                                               policy_snapshot=[], settings_snapshot={})
        self.assertFalse(MessageSummary.objects.get(pk=row.pk).valid)
        refresh_batch()
        WorkItem.objects.filter(pk=job.pk).update(status='DONE')
        self.assertFalse(MessageSummary.objects.get(pk=row.pk).valid)
        refresh_batch()
        Evaluation.objects.filter(pk=evaluation.pk).update(settings_snapshot={'incident_assessment': {'incomplete': True}})
        self.assertFalse(MessageSummary.objects.get(pk=row.pk).valid)

    def test_keyset_ties_forward_backward_and_fallback(self):
        date = timezone.now()
        for n in range(31):
            self.message(n, created_at=date - timedelta(days=n // 15))
        for order in ("asc", "desc"):
            rows = Message.objects.order_by("created_at" if order == "asc" else "-created_at", "pk")
            expected = list(rows.values_list("pk", flat=True))
            cursor, found = "", []
            for number in range(1, 8):
                params = QueryDict("", mutable=True)
                params.update({"sort": "date", "order": order, "cursor": cursor})
                request = SimpleNamespace(GET=params, mice_list_count_token="a" * 64)
                page = WorkspacePaginator(rows, 5, request=request).get_page(number)
                found.extend(r.pk for r in page)
                if number > 1:
                    params["cursor"] = page.previous_cursor
                    back = WorkspacePaginator(rows, 5, request=request).get_page(number - 1)
                    self.assertEqual([r.pk for r in back], expected[(number - 2) * 5:(number - 1) * 5])
                cursor = getattr(page, "next_cursor", "")
            self.assertEqual(found, expected)
            params["cursor"] = "expired-or-invalid"
            page = WorkspacePaginator(rows, 5, request=request).get_page(6)
            self.assertEqual([r.pk for r in page], expected[25:30])

    def test_cyrillic_lookup_uses_matching_index(self):
        row = self.message()
        self.assertEqual(Message.objects.get(subject__unicode_icontains="пРОВЕРКА").pk, row.pk)
        # Necessary ASCII predicates may collide, the Unicode condition must not.
        Message.objects.filter(pk=row.pk).update(subject="ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456 %_\\")
        self.assertFalse(Message.objects.filter(subject__unicode_icontains="абв").exists())
        self.assertTrue(Message.objects.filter(subject__unicode_icontains="%_\\").exists())
        Message.objects.filter(pk=row.pk).update(subject="Проверка")
        with connection.cursor() as cursor:
            cursor.execute("SET enable_seqscan = off")
            try:
                plan = Message.objects.filter(subject__unicode_icontains="проверка").explain(
                    analyze=True, buffers=True)
                self.assertIn("mice_msg_subject_trgm", plan)
            finally:
                cursor.execute("RESET enable_seqscan")

    def test_fragment_reuse_requires_current_access_session_and_snapshot(self):
        from records.workspace_options import DEFAULTS
        row = self.message()
        factory = RequestFactory()

        def request(token="", session_key="session-a", allowed=True):
            value = factory.get('/messages/', HTTP_HX_REQUEST='true',
                                HTTP_HX_TARGET='record-results', HTTP_X_MICE_LIST_TOKEN=token)
            value.user = SimpleNamespace(pk='analyst', access_version=1,
                                         is_authenticated=True, has_perm=lambda p: allowed)
            class Session(dict):
                pass
            value.session = Session()
            value.session.session_key = session_key
            value.META['CSRF_COOKIE'] = 'a' * 32
            return value

        view = list_workspace(lambda req: HttpResponse('fresh'))
        with patch('records.workspace_options.options', return_value=DEFAULTS.copy()):
            first = view(request())
            token = first['X-MICE-List-Token']
            self.assertEqual(view(request(token)).status_code, 204)
            self.assertEqual(view(request(token, session_key='session-b')).status_code, 200)
            self.assertEqual(view(request(token, allowed=False)).status_code, 403)
            row.delete()
            self.assertEqual(view(request(token)).status_code, 200)

    def test_fragment_reuse_ignores_metrics_audit_and_other_users_reads(self):
        from records.models import Audit, Metric, ReadReceipt, Setting
        from identity.models import User
        from records.workspace_options import DEFAULTS
        from django.core.cache import caches
        caches['workspace'].clear()
        row = self.message()
        other = User.objects.create(username='cache-other')
        factory = RequestFactory()
        calls = []

        def request(token=''):
            value = factory.get('/messages/', HTTP_HX_REQUEST='true',
                                HTTP_HX_TARGET='record-results', HTTP_X_MICE_LIST_TOKEN=token)
            value.user = SimpleNamespace(pk='analyst', access_version=1,
                is_authenticated=True, has_perm=lambda p: True)
            value.session = type('Session', (dict,), {'session_key': 'stable-session'})()
            value.META['CSRF_COOKIE'] = 'b' * 32
            return value

        def messages(req):
            calls.append(1)
            return HttpResponse('<div id="record-results">cached</div>')

        view = list_workspace(messages)
        with patch('records.workspace_options.options', return_value=DEFAULTS.copy()), patch(
                'records.workspace_cache.redis_request', side_effect=OSError('offline')):
            first = view(request())
            token = first['X-MICE-List-Token']
            Metric.objects.create(service='test', values={})
            Audit.objects.create(actor='test', action='test', target='test', details={})
            ReadReceipt.objects.create(user=other, message=row)
            WorkItem.objects.create(kind='maintenance.unrelated', queue='maintenance', deduplication_key='unrelated')
            Setting.objects.create(key='unrelated-transport', value={'changed': True})
            self.assertEqual(view(request(token)).status_code, 204)
            hit = view(request())
            self.assertEqual(hit['X-MICE-List-Cache'], 'hit')
            self.assertEqual(hit.content, first.content)
            self.assertEqual(len(calls), 1)
            from records.workspace_cache import clear_cache
            clear_cache()
            self.assertEqual(view(request(token)).status_code, 200)
            self.assertEqual(len(calls), 2)
            token = view(request())['X-MICE-List-Token']
            Message.objects.filter(pk=row.pk).update(subject='changed')
            self.assertEqual(view(request(token)).status_code, 200)
            self.assertEqual(len(calls), 3)
            import time
            current = view(request())['X-MICE-List-Token']
            with patch('django.core.signing.time.time', return_value=time.time() + 16):
                self.assertEqual(view(request(current)).status_code, 200)
            self.assertEqual(len(calls), 4)

    def test_dependency_revision_rolls_back_and_receipts_are_user_scoped(self):
        from django.db import transaction
        from identity.models import User
        from records.models import ReadReceipt
        from records.list_performance import dependency_revision
        row = self.message()
        user = User.objects.create(username='revision-reader')
        request = SimpleNamespace(user=user)
        with connection.cursor() as cursor:
            initial = dependency_revision(cursor, request, 'messages')
            with transaction.atomic():
                Message.objects.filter(pk=row.pk).update(subject='uncommitted')
                self.assertNotEqual(dependency_revision(cursor, request, 'messages'), initial)
                transaction.set_rollback(True)
            self.assertEqual(dependency_revision(cursor, request, 'messages'), initial)
            ReadReceipt.objects.create(user=user, message=row)
            self.assertNotEqual(dependency_revision(cursor, request, 'messages'), initial)

    def test_redis_failure_oom_and_restart_fall_back_to_local(self):
        from django.test import override_settings
        from django.core.cache import caches
        from records.workspace_cache import get_count, set_count, clear_cache
        key = 'workspace-count:' + 'b' * 64
        with override_settings(MICE_WORKSPACE_REDIS_URL='redis://workspace-cache:6379/0'):
            for error in (OSError('stopped'), ValueError('OOM'), ConnectionResetError('restarted')):
                with self.subTest(error=error), patch('records.workspace_cache.redis_request', side_effect=error):
                    caches['workspace'].clear()
                    self.assertIsNone(get_count(key))
                    set_count(key, 17)
                    self.assertEqual(get_count(key), 17)
                    self.assertFalse(clear_cache())
                    self.assertIsNone(get_count(key))

    def test_draft_index_repair(self):
        import importlib
        migration = importlib.import_module('records.migrations.0023_workspace_cyrillic_indexes')
        original = importlib.import_module('records.migrations.0021_workspace_search_indexes')
        name, table, definition = original.INDEXES[8]
        with connection.cursor() as cursor:
            cursor.execute('DROP INDEX ' + name)
            cursor.execute(f'CREATE INDEX {name} ON {table} {definition}')
        with connection.schema_editor(atomic=False) as editor:
            migration.repair_indexes(None, editor)
        with connection.cursor() as cursor:
            cursor.execute('SELECT indexdef FROM pg_indexes WHERE indexname = %s', [name])
            self.assertIn('ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456', cursor.fetchone()[0])