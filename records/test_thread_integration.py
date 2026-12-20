"""Targeted database/HTTP acceptance; no analysis, models, broker or live data."""
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from django.db import close_old_connections, connection
from django.db.migrations.executor import MigrationExecutor
from django.template.loader import get_template
from django.test import TestCase, TransactionTestCase

from identity.models import User
from records.models import Blob, MailThread, MailThreadEntry, MailThreadToken, Message, Setting
from records.test_pr58_integration import login
from records.test_read_state import make_incident
from records.thread_index import CURSOR, refresh_batch


def make_mail(index, *, own="", parents="", subject="Contract", headers=None):
    data = (f"From: a@x\r\nTo: b@y\r\nSubject: {subject}\r\n"
            f"Date: Tue, 01 Dec 2026 10:00:00 +0000\r\nMessage-ID: <{own or str(index) + '@x'}>\r\n"
            f"References: {parents}\r\n\r\nBody").encode()
    blob = Blob.objects.create(sha=f"{index:064x}", data=data, size=len(data))
    return Message.objects.create(original_sha_ref=blob, format="eml", subject=subject, sender="a@x",
                                  recipients=["b@y"], headers=headers or {})


class ThreadDatabaseTests(TestCase):
    def test_late_parent_idempotence_and_reanalysis(self):
        child = make_mail(100, parents="<parent@x>")
        refresh_batch()
        original_thread = MailThreadEntry.objects.get(pk=child.pk).thread_id
        parent = make_mail(101, own="parent@x")
        refresh_batch()
        self.assertEqual(MailThreadEntry.objects.values("thread_id").distinct().count(), 1)
        self.assertEqual(MailThreadEntry.objects.get(pk=parent.pk).thread_id, original_thread)
        snapshot = list(MailThreadEntry.objects.order_by("pk").values_list("pk", "thread_id"))
        self.assertEqual(refresh_batch()["changed"], 0)
        self.assertEqual(snapshot, list(MailThreadEntry.objects.order_by("pk").values_list("pk", "thread_id")))
        child.status = "PARTIAL"
        child.save(update_fields=["status"])
        refresh_batch()
        self.assertEqual(snapshot, list(MailThreadEntry.objects.order_by("pk").values_list("pk", "thread_id")))
        self.assertEqual(Message.objects.get(pk=parent.pk).status, "PENDING")

    def test_duplicate_import_and_conflicting_ids(self):
        first = make_mail(110, own="reused@x")
        second = make_mail(111, own="reused@x", subject="Unrelated")
        refresh_batch()
        self.assertEqual(MailThread.objects.count(), 2)
        refresh_batch()
        self.assertEqual(MailThreadEntry.objects.count(), 2)
        self.assertEqual(Message.objects.get(original_sha_ref=first.original_sha_ref).pk, first.pk)

    def test_delete_bridge_splits_and_cascades_metadata(self):
        a = make_mail(120, own="a@x")
        bridge = make_mail(121, own="bridge@x", parents="<a@x> <b@x>")
        b = make_mail(122, own="b@x")
        refresh_batch()
        self.assertEqual(MailThread.objects.count(), 1)
        bridge.delete()
        refresh_batch()
        self.assertEqual(MailThreadEntry.objects.count(), 2)
        self.assertEqual(MailThread.objects.count(), 2)
        self.assertFalse(MailThreadToken.objects.filter(entry_id=bridge.pk).exists())
        a.delete()
        b.delete()
        refresh_batch()
        self.assertFalse(MailThread.objects.exists())

    def test_failure_isolated_and_retryable(self):
        message = make_mail(130)
        with patch("records.thread_index.regroup", side_effect=RuntimeError("failure")):
            self.assertEqual(refresh_batch()["failed"], 1)
        self.assertEqual(Message.objects.get(pk=message.pk).status, "PENDING")
        self.assertFalse(MailThreadEntry.objects.exists())
        self.assertEqual(refresh_batch()["changed"], 1)

    def test_top_level_duplicate_headers_not_attachment_headers(self):
        message = make_mail(140)
        raw = (b"From: a@x\r\nTo: b@y\r\nMessage-ID: <one@x>\r\nMessage-ID: <two@x>\r\n"
               b"Content-Type: multipart/mixed; boundary=test\r\n\r\n--test\r\n"
               b"Content-Type: message/rfc822\r\n\r\nMessage-ID: <attached@x>\r\n\r\nBody\r\n--test--")
        Blob.objects.filter(pk=message.original_sha_ref_id).update(data=raw, size=len(raw))
        refresh_batch()
        self.assertEqual(MailThreadEntry.objects.get(pk=message.pk).own_ids, ["one@x", "two@x"])

    def test_msg_uses_saved_transport_headers(self):
        message = make_mail(150, headers={"Message-ID": "<outlook@x>", "References": ["<a@x>", "<b@x>"]})
        message.format = "msg"
        message.save(update_fields=["format"])
        refresh_batch()
        entry = MailThreadEntry.objects.get(pk=message.pk)
        self.assertEqual(entry.own_ids, ["outlook@x"])
        self.assertEqual(entry.parent_ids, ["a@x", "b@x"])

    def test_templates_compile(self):
        for name in ("messages", "message", "incident", "_conversation", "_threads"):
            get_template(f"records/{name}.html")

    def test_migrations_are_additive_and_schedule_reversible(self):
        executor = MigrationExecutor(connection)
        migration = executor.loader.get_migration("records", "0016_mailthread_mailthreadentry_mailthreadtoken")
        self.assertTrue(all(type(op).__name__ == "CreateModel" for op in migration.operations))
        state = executor.loader.project_state()
        schedule = state.apps.get_model("pipeline", "PeriodicSchedule").objects.get(kind="maintenance.mail_threads")
        self.assertEqual(schedule.interval_seconds, 30)


class ThreadHTTPTests(TestCase):
    def setUp(self):
        self.actor = User.objects.create_user("threads-analyst", "long-test-password", role="analyst", originals=True)
        self.restricted = User.objects.create_user("threads-restricted", "long-test-password", role="analyst")
        self.incident = make_incident(200)
        self.message = self.incident.message
        refresh_batch()
        login(self.client, self.actor)

    def test_navigation_current_message_and_risk(self):
        response = self.client.get(f"/messages/{self.message.pk}/?tab=conversation")
        self.assertContains(response, 'data-initial-tab="message-conversation"')
        self.assertContains(response, "Переписка (1)")
        self.assertContains(response, "Текущее письмо")
        self.assertContains(response, "Текущий риск 75/100")
        response = self.client.get(f"/incidents/{self.incident.pk}/")
        self.assertContains(response, f'/messages/{self.message.pk}/?tab=conversation')
        self.assertContains(response, "Связанная переписка")
        response = self.client.get("/messages/?view=threads&range=all")
        self.assertContains(response, "75/100")
        self.assertContains(response, 'data-resizable-table="mail-threads"')
        self.assertNotContains(response, 'id="bulk-reanalysis"')

    def test_permission_gates_links_counts_and_direct_query(self):
        login(self.client, self.restricted)
        self.assertEqual(self.client.get("/messages/?view=threads").status_code, 403)
        for path in (f"/messages/{self.message.pk}/?tab=conversation", f"/incidents/{self.incident.pk}/"):
            response = self.client.get(path)
            self.assertNotContains(response, "Связанная переписка")
            self.assertNotContains(response, 'id="message-conversation"')
            self.assertNotContains(response, "Переписка (1)")

    def test_filters_htmx_and_no_grouping_on_get(self):
        with patch("records.thread_index.refresh_batch", side_effect=AssertionError("GET must not index")):
            response = self.client.get("/messages/?view=threads&q=missing&range=all", HTTP_HX_REQUEST="true")
            self.assertContains(response, "Цепочек нет")
            self.assertContains(response, "view=messages")
            self.assertContains(response, "q=missing")
            response = self.client.get("/messages/?range=all")
            self.assertContains(response, 'name="message_ids"')
            self.assertContains(response, 'data-resizable-table="messages"')

    def test_independent_pagination_preserves_filters(self):
        messages = [make_mail(400 + index, subject=f"Separate {index}") for index in range(51)]
        refresh_batch(limit=100)
        response = self.client.get("/messages/?view=threads&range=all&page=7&thread_page=2&sort=date&order=asc")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["thread_page"].number, 2)
        self.assertContains(response, "page=7")
        self.assertContains(response, "sort=date")
        self.assertContains(response, "order=asc")
        self.assertContains(response, "thread_page=1")
        thread = MailThreadEntry.objects.get(pk=self.message.pk).thread
        MailThreadEntry.objects.filter(pk__in=[row.pk for row in messages]).update(thread=thread)
        response = self.client.get(f"/messages/{self.message.pk}/?tab=conversation&conversation_page=2")
        self.assertEqual(response.context["conversation_page"].number, 2)
        self.assertContains(response, "Переписка (52)")
        self.assertContains(response, "conversation_page=1")

    def test_filtered_conversation_risk_includes_unmatched_member(self):
        other = make_incident(250)
        other.risk = 99
        other.save(update_fields=["risk"])
        refresh_batch()
        thread = MailThreadEntry.objects.get(pk=self.message.pk).thread
        MailThreadEntry.objects.filter(pk=other.message_id).update(thread=thread)
        response = self.client.get(f"/messages/?view=threads&range=all&q={self.message.pk}")
        self.assertContains(response, "99/100")
        self.assertEqual(response.context["thread_page"].object_list[0].total, 2)


class ThreadConcurrencyTests(TransactionTestCase):
    def test_new_migrations_reverse_and_reapply_without_touching_mail(self):
        message = make_mail(350)
        refresh_batch()
        executor = MigrationExecutor(connection)
        # Exercise only the two thread migrations. Rolling the whole project
        # back past later irreversible data migrations is no longer possible.
        loader = executor.loader
        keys = [("records", "0016_mailthread_mailthreadentry_mailthreadtoken"),
                ("pipeline", "0009_mail_thread_schedule")]
        for key in reversed(keys):
            state = loader.project_state([key], at_end=False)
            with connection.schema_editor() as editor:
                loader.get_migration(*key).unapply(state, editor)
        self.assertNotIn(MailThread._meta.db_table, connection.introspection.table_names())
        self.assertTrue(Message.objects.filter(pk=message.pk).exists())
        for key in keys:
            state = loader.project_state([key], at_end=False)
            with connection.schema_editor() as editor:
                loader.get_migration(*key).apply(state, editor)
        self.assertTrue(Message.objects.filter(pk=message.pk).exists())
        self.assertEqual(refresh_batch()["changed"], 1)

    def test_concurrent_batches_are_serialized(self):
        make_mail(300, own="a@x")
        make_mail(301, parents="<a@x>")
        Setting.objects.create(pk=CURSOR, value={})

        def run():
            close_old_connections()
            try:
                return refresh_batch()
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: run(), range(2)))
        self.assertTrue(all(result["failed"] == 0 for result in results))
        self.assertEqual(MailThreadEntry.objects.count(), 2)
        self.assertEqual(MailThread.objects.count(), 1)