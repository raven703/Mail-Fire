from datetime import timedelta
from time import perf_counter
from types import SimpleNamespace

from django.db import connection
from django.http import QueryDict
from django.test import RequestFactory, SimpleTestCase, TestCase
from django.test.utils import CaptureQueriesContext
from django.template.loader import get_template
from django.utils import timezone

from records.communications import activity, index_message, index_status, pairs, refresh_batch
from records.catalogs import AddressForm, catalog, employee_search, filtered_rows
from records.models import Address, Blob, CommunicationEdge, CommunicationProjection, DirectoryEmployee, Identity, Message


class CommunicationTests(SimpleTestCase):
    def test_pairs_normalize_deduplicate_and_never_connect_recipients(self):
        self.assertEqual(pairs("A@EXAMPLE.ORG", ["b@example.org", " B@EXAMPLE.ORG", "c@example.org", "invalid"]),
                         [("a@example.org", "b@example.org"), ("a@example.org", "c@example.org")])

    def test_templates(self):
        for name in ("catalog", "_catalog_card"):
            get_template("records/" + name + ".html")


class CommunicationDatabaseTests(TestCase):
    def request(self, path, originals=True, admin=True):
        request = RequestFactory().get(path)
        request.user = SimpleNamespace(is_authenticated=True, pk="admin", has_perm=lambda perm:
            admin if perm == "identity.administer" else originals)
        return request

    def test_exact_filters_pin_and_period_navigation(self):
        employee = Identity.objects.create(name="Один", department="", active=False)
        Identity.objects.create(name="Один Другой", department="ИТ")
        DirectoryEmployee.objects.create(source_key="source:key", identity=employee)
        params = QueryDict("department=__empty__&source=directory&status=inactive&filter=Один&filter=Один")
        self.assertEqual(list(filtered_rows("employees", params)), [employee])
        response = catalog(self.request("/employees/?filter=Один&q=ИТ&pin=1&days=7&page=2"), "employees")
        values = QueryDict(response.url.split("?", 1)[1])
        self.assertEqual(values.getlist("filter"), ["Один", "ИТ"])
        self.assertEqual(values["days"], "7")
        self.assertNotIn("page", values)
        self.assertEqual(catalog(self.request("/employees/", originals=False, admin=False), "employees").status_code, 403)
        response = catalog(self.request("/employees/", originals=False), "employees", employee.pk)
        self.assertNotIn("Почтовая активность".encode(), response.content)
        self.assertEqual(employee_search(self.request("/api/employees/search/", admin=False)).status_code, 403)

    def test_repair_empty_invalid_no_original_custom_period_and_stale_job(self):
        from pipeline.services import StaleAttempt
        from records.communications import maintain
        from unittest.mock import patch

        blob = Blob.objects.create(sha="b" * 64, data=b"", size=0)
        message = Message.objects.create(original_sha_ref=blob, format="eml", sender="sender@example.org", recipients=[])
        self.assertEqual(index_status()["pending"], 1)
        self.assertEqual(refresh_batch(2)["changed"], 1)
        self.assertEqual(index_status()["pending"], 0)
        self.assertEqual(activity([message.sender])["outgoing"], 1)
        self.assertEqual(activity([message.sender], start=timezone.now() - timedelta(days=10),
                                  end=timezone.now() - timedelta(days=1))["outgoing"], 0)
        message.recipients = ["bad", "recipient@example.org", "RECIPIENT@example.org"]
        message.save(update_fields=["recipients"])
        refresh_batch(2)
        self.assertEqual(CommunicationEdge.objects.count(), 1)
        with patch("pipeline.services.locked_current", side_effect=StaleAttempt):
            with self.assertRaises(StaleAttempt):
                maintain(SimpleNamespace(pk="unused", token="stale"))
        message.delete()
        self.assertFalse(index_message(message))

    def test_synthetic_catalog_5000_and_archive_100000(self):
        started = perf_counter()
        people = [Identity(name=f"Synthetic {i:05d}", department="Synthetic") for i in range(5000)]
        Identity.objects.bulk_create(people, batch_size=500)
        Address.objects.bulk_create([Address(email=f"person{i}@example.org", identity=person)
                                     for i, person in enumerate(people)], batch_size=500)
        blobs = [Blob(sha=f"{i:064x}", data=b"", size=0) for i in range(100000)]
        Blob.objects.bulk_create(blobs, batch_size=1000)
        messages = [Message(original_sha_ref=blob, format="eml", sender="person0@example.org", recipients=["outside@example.org"])
                    for blob in blobs]
        Message.objects.bulk_create(messages, batch_size=1000)
        CommunicationProjection.objects.bulk_create([CommunicationProjection(message=m, fingerprint="synthetic")
                                                     for m in messages], batch_size=1000)
        CommunicationEdge.objects.bulk_create([
            CommunicationEdge(projection_id=m.pk, sender=m.sender, recipient="outside@example.org", observed_at=m.created_at)
            for m in messages], batch_size=1000)
        loaded = perf_counter()
        with CaptureQueriesContext(connection) as queries:
            response = employee_search(self.request("/api/employees/search/?q=Synthetic"))
        import json
        self.assertEqual(len(json.loads(response.content)["results"]), 20)
        self.assertEqual(len(queries), 1)
        with CaptureQueriesContext(connection) as queries:
            html = AddressForm().as_p()
        self.assertNotIn("Synthetic 04999", html)
        self.assertEqual(len(queries), 0)
        with CaptureQueriesContext(connection) as queries:
            response = catalog(self.request("/employees/"), "employees")
        self.assertEqual(response.status_code, 200)
        self.assertLess(len(queries), 12)
        page_queries = len(queries)
        with CaptureQueriesContext(connection) as queries:
            report = activity(["person0@example.org"])
        self.assertEqual(report["outgoing"], 100000)
        self.assertLess(len(queries), 14)
        print(f"Synthetic: setup={loaded-started:.3f}s, lookup/page/card={perf_counter()-loaded:.3f}s; "
              f"page_queries={page_queries}, card_queries={len(queries)}")

    def test_reanalysis_alias_deduplication_and_retention(self):
        owner = Identity.objects.create(name="Сотрудник")
        Address.objects.create(email="one@example.org", identity=owner)
        Address.objects.create(email="two@example.org", identity=owner)
        blob = Blob.objects.create(sha="a" * 64, data=b"x", size=1)
        message = Message.objects.create(original_sha_ref=blob, format="eml", sender="outside@example.org",
                                         recipients=["one@example.org", "two@example.org"])
        self.assertTrue(index_message(message))
        self.assertFalse(index_message(message))
        self.assertEqual(CommunicationEdge.objects.count(), 2)
        report = activity(["one@example.org", "two@example.org"], now=timezone.now())
        self.assertEqual(report["incoming"], 1)
        self.assertEqual(report["top"][0]["count"], 1)
        self.assertEqual((report["top"][0]["incoming"], report["top"][0]["outgoing"]), (1, 0))
        message.recipients = ["one@example.org"]
        message.save(update_fields=["recipients"])
        self.assertTrue(index_message(message))
        self.assertEqual(CommunicationEdge.objects.count(), 1)
        message.delete()
        self.assertFalse(CommunicationEdge.objects.exists())

    def test_network_and_drilldown_use_the_same_messages(self):
        import json
        from identity.models import User
        from records.models import Incident, MailEvent
        from records.messages import filtered_messages
        from records.workspace import incidents
        from unittest.mock import patch

        person = Identity.objects.create(name="Сотрудник")
        peer = Identity.objects.create(name="Корреспондент")
        for who, names in ((person, ("a", "b")), (peer, ("c", "d"))):
            for name in names:
                Address.objects.create(email=name + "@example.org", identity=who)
        now = timezone.now()
        for i, (sender, recipients) in enumerate([("a", ["b", "c", "d"]), ("d", ["a", "b"])]):
            blob = Blob.objects.create(sha=str(i) * 64, data=b"", size=0)
            mail = Message.objects.create(original_sha_ref=blob, format="eml", sender=sender+"@example.org",
                recipients=[r+"@example.org" for r in recipients], created_at=now - timedelta(days=2))
            index_message(mail)
        event = MailEvent.objects.create(message=mail, source="test", source_key="pair")
        Incident.objects.create(message=mail, event=event, risk=60, findings=[], policy_hits=[], status="CLOSED")
        user = User.objects.create_superuser("network", "test-password-long", originals=True)
        path = "/employees/" + person.pk + "/"
        params = dict(network=1, range="custom", start=(now-timedelta(days=3)).isoformat(),
                      end=(now-timedelta(days=1)).isoformat(), filter=["first", "second"])
        def call(**kw):
            request = RequestFactory().get(path, {**params, **kw})
            request.user = user
            return catalog(request, "employees", person.pk)
        self.assertEqual(call(limit=51).status_code, 400)
        for limit in (10, 20, 50):
            item, = json.loads(call(limit=limit).content)["top"]
            self.assertEqual(item["count"], 2)
            self.assertEqual((item["incoming"], item["outgoing"]), (1, 1))
            self.assertIn("filter=first&filter=second", item["card"])
        data = json.loads(call(other=item["email"]).content)
        self.assertEqual((data["incoming"], data["outgoing"], data["incidents"]), (1, 1, 1))
        self.assertEqual(json.loads(call(focus=item["email"]).content)["label"], peer.name)
        for side in ("in", "out"):
            request = RequestFactory().get(data["messages_url"] + "&contact_side=" + side)
            request.session, request.user = {}, user
            rows = filtered_messages(request)[0]
            self.assertEqual(rows.count(), 1)
            self.assertEqual(rows.get().pk == mail.pk, side == "in")
        request = RequestFactory().get(data["incidents_url"])
        request.session, request.user = {}, user
        with patch("records.workspace.render") as render:
            from django.http import HttpResponse
            render.return_value = HttpResponse()
            incidents(request)
            self.assertEqual(render.call_args.args[2]["page"].paginator.count, 1)
        with patch.object(user, "has_perm", side_effect=lambda perm: perm == "identity.administer"):
            self.assertEqual(call().status_code, 403)
