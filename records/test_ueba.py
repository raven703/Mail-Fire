"""Targeted Django/PostgreSQL checks for the new module only."""
from types import SimpleNamespace
from datetime import datetime, timedelta, timezone as utc
from unittest.mock import patch

from django.test import RequestFactory, SimpleTestCase, TestCase
from django.template.loader import get_template
from django.utils import timezone

from records.models import Address, Blob, Identity, Message, UebaDaily, UebaDay, UebaObservation, UebaProfile, UebaSignal
from records.ueba import collect, inbound_spam, message_features, publish_rows, restart_day, score_rows, scoped_entity, step
from records.ueba_config import defaults


class UebaScopeTests(SimpleTestCase):
    def test_trust_and_scope(self):
        config = {**defaults(), "enabled": True, "domains": ["example.org"]}
        self.assertIsNone(scoped_entity("x@external.org", [], config))
        self.assertIsNone(scoped_entity("x@sub.example.org", [], config))
        self.assertEqual(scoped_entity("x@example.org", [], config)["kind"], "address")
        self.assertFalse(inbound_spam({"X-Spam-Status": "Yes, score=12"}, False))
        self.assertTrue(inbound_spam({"X-Spam-Status": "Yes, score=12"}, True))
        self.assertFalse(inbound_spam({"X-Spam-Status": ["Yes", "No"]}, True))
        with patch("records.ueba.next_day") as work:
            self.assertEqual(step({**config, "enabled": False}), {"status": "disabled"})
            self.assertEqual(step({**config, "domains": []}), {"status": "disabled"})
            work.assert_not_called()

    def test_new_templates_compile(self):
        for name in ("ueba", "ueba_profile", "ueba_settings", "_ueba_reason", "_ueba_message_context"):
            get_template("records/" + name + ".html")


class UebaDatabaseTests(TestCase):
    def test_scoped_deduplicated_aliases_checkpoint_and_external_sender(self):
        person = Identity.objects.create(name="Сотрудник", department="ИТ")
        Address.objects.create(email="a@example.org", identity=person, kind="internal")
        Address.objects.create(email="alias@example.org", identity=person, kind="internal")
        for idx, (sender, recipients) in enumerate([
            ("outside@example.net", ["a@example.org", "alias@example.org", "a@example.org"]),
            ("a@example.org", ["external@example.net", "external@example.net"]),
            ("outside@example.net", ["other@example.net"]),
        ]):
            blob = Blob.objects.create(sha=str(idx) * 64, data=b"x", size=1)
            Message.objects.create(original_sha_ref=blob, format="eml", sender=sender, recipients=recipients,
                                   status="ANALYZED", created_at=datetime(2040, 1, 1, tzinfo=utc.utc))
        day = UebaDay.objects.create(generation=1, date=datetime(2040, 1, 1).date())
        config = {**defaults(), "enabled": True, "domains": ["example.org"]}
        self.assertEqual(collect(day, config), 3)
        publish_rows(day)
        row = UebaDaily.objects.get(day=day)
        self.assertEqual(row.profile.identity_id, person.pk)
        self.assertEqual(row.values["incoming"], 1)
        self.assertEqual(row.values["outgoing"], 1)
        self.assertEqual(row.values["external_contacts"], 1)
        self.assertEqual(UebaProfile.objects.count(), 1)
        self.assertEqual(collect(day, config), 0)
        row.refresh_from_db()
        self.assertEqual(row.values["outgoing"], 1)


class UebaRepairTests(TestCase):
    def setUp(self):
        self.stamp = datetime(2040, 2, 1, 12, tzinfo=utc.utc)
        self.config = {**defaults(), "enabled": True, "domains": ["ueba-synthetic.example"],
                       "available_domains": ["ueba-synthetic.example", "other-corporate.example"], "forest_enabled": False}
        self.day = UebaDay.objects.create(generation=1, date=self.stamp.date())
        self.person = Identity.objects.create(name="UEBA Synthetic", department="Original")
        self.address = Address.objects.create(email="one@ueba-synthetic.example", identity=self.person, kind="internal")
        self.config["detectors"]["outgoing"].update(mode="manual", threshold=1)

    def message(self, number, **kwargs):
        blob = Blob.objects.create(sha=f"{number + 10000000:064x}", data=b"", size=0)
        return Message.objects.create(original_sha_ref=blob, format="eml", sender=self.address.email,
            recipients=["external@example.net"], created_at=self.stamp, status=kwargs.pop("status", "ANALYZED"), **kwargs)

    def complete(self):
        with patch("records.ueba.timezone.now", return_value=self.stamp + timedelta(days=1)):
            while self.day.stage == "collecting":
                collect(self.day, self.config)
            publish_rows(self.day)
            while self.day.stage == "scoring":
                score_rows(self.day, self.config)

    def test_repair_late_parse_dlp_alias_reassignment_deletion_and_reviews(self):
        from records.models import Incident, MailEvent
        first = self.message(1, status="PENDING")
        second = self.message(2)
        self.complete()
        row = UebaDaily.objects.get(day=self.day, profile__identity=self.person)
        signal = row.signals.get(detector="outgoing")
        signal.status, signal.reviewed_by = "allowed", "synthetic-reviewer"
        signal.save()
        self.assertEqual(self.day.unparsed, 1)
        first.status = "ANALYZED"
        first.save(update_fields=["status"])
        event = MailEvent.objects.create(message=first, source="eml", envelope={})
        incident = Incident.objects.create(message=first, event=event, risk=50, findings=[])
        other = Identity.objects.create(name="Another Synthetic", department="Changed")
        self.address.identity = other
        self.address.save(update_fields=["identity"])
        restart_day(self.day)
        with patch("records.ueba.COLLECT_BATCH", 1):
            collect(self.day, self.config)
        row.refresh_from_db()
        self.assertEqual(row.values["outgoing"], 2)  # old snapshot until publication
        self.complete()
        row.refresh_from_db(); signal.refresh_from_db()
        self.assertEqual(row.values["outgoing"], 2)
        self.assertEqual(row.values["dlp"], 1)
        self.assertEqual(self.day.unparsed, 0)
        self.assertEqual(row.profile.identity_id, self.person.pk)
        self.assertEqual(row.department, "Original")
        self.assertEqual(signal.status, "allowed")
        self.assertFalse(row.training_allowed)
        incident.status = "FALSE_POSITIVE"
        incident.save(update_fields=["status"])
        restart_day(self.day); self.complete(); row.refresh_from_db()
        self.assertTrue(row.training_allowed)
        incident.delete()
        second.delete()
        restart_day(self.day); self.complete(); row.refresh_from_db(); signal.refresh_from_db()
        self.assertEqual(row.values["outgoing"], 1)
        self.assertFalse(signal.current)
        self.assertEqual(signal.reviewed_by, "synthetic-reviewer")
        event.delete()
        first.delete()
        restart_day(self.day); self.complete(); row.refresh_from_db()
        self.assertEqual(row.values["outgoing"], 0)

    def test_new_external_after_seven_eligible_days(self):
        profile = UebaProfile.objects.create(generation=1, key="employee:" + self.person.pk,
            identity=self.person, label=self.person.name, kind="employee")
        for offset in range(1, 8):
            day = UebaDay.objects.create(generation=1, date=self.day.date - timedelta(days=offset),
                                         stage="complete", closed=True)
            UebaDaily.objects.create(day=day, profile=profile, values={"outgoing": 5},
                                     peer_hashes=[f"known-{offset}"], training_allowed=True)
        row = UebaDaily.objects.create(day=self.day, profile=profile, values={"outgoing": 3},
                                       peer_hashes=["known-1", "known-7", "new"])
        score_rows(self.day, self.config)
        row.refresh_from_db()
        self.assertTrue(row.values["new_external_known"])
        self.assertEqual(row.values["new_external"], 1)

    def test_current_future_incomplete_and_department_history_are_excluded(self):
        from records.ueba import group_history
        profile = UebaProfile.objects.create(generation=1, key="employee:" + self.person.pk,
            identity=self.person, label=self.person.name, department="Wrong current department")
        for offset in (-1, 0, 1):
            day, _ = UebaDay.objects.get_or_create(generation=1, date=self.day.date + timedelta(days=offset),
                defaults={"stage": "complete", "closed": True})
            for idx in range(3):
                peer, _ = UebaProfile.objects.get_or_create(generation=1, key=f"synthetic:{idx}",
                    defaults={"label": "Synthetic", "kind": "employee", "department": "New"})
                UebaDaily.objects.create(day=day, profile=peer, department="Original", values={"outgoing": 10}, training_allowed=True)
        self.assertEqual(len(group_history(profile, self.day, self.config, "Original")), 3)
        prior = UebaDay.objects.get(date=self.day.date - timedelta(days=1))
        prior.unparsed = 1; prior.save()
        self.assertEqual(group_history(profile, self.day, self.config, "Original"), [])

    def test_acl_and_stale_worker_rollback(self):
        from pipeline.services import StaleAttempt
        from records.ueba import maintain
        from records.ueba_views import dashboard, profile_page, feedback, settings_page
        request = RequestFactory().get("/ueba/")
        request.user = SimpleNamespace(is_authenticated=True, has_perm=lambda _: False)
        self.assertEqual(dashboard(request).status_code, 403)
        self.assertEqual(profile_page(request, 0).status_code, 403)
        self.assertEqual(settings_page(request).status_code, 403)
        request = RequestFactory().post("/ueba/signals/0/review/", {"status": "allowed"})
        request.user = SimpleNamespace(is_authenticated=True, has_perm=lambda p: p in {"identity.access_mice", "identity.view_originals"})
        self.assertEqual(feedback(request, 0).status_code, 403)
        with patch("pipeline.services.locked_current", side_effect=StaleAttempt), patch("records.ueba.step") as work:
            with self.assertRaises(StaleAttempt):
                maintain(SimpleNamespace(pk="synthetic", token="expired"))
            work.assert_not_called()

    def test_spam_outgoing_and_non_scoped_corporate_domain(self):
        entity = {"key": "employee:" + self.person.pk, "identity_id": self.person.pk,
                  "label": "Synthetic", "department": "Original", "kind": "employee"}
        data = message_features(self.address.email, ["one@other-corporate.example"], {self.address.email: entity},
            trusted=True, headers={"X-Spam-Flag": "YES"}, attached_bytes=10, incident=True,
            stamp=self.stamp, config=self.config)[entity["key"]]
        self.assertEqual(data["values"]["outgoing"], 1)
        self.assertEqual(data["values"]["external_outgoing"], 0)
        self.assertEqual(data["values"]["dlp"], 1)
        for _ in range(1000):
            data = message_features("spam@external.example", [self.address.email, self.address.email],
                {self.address.email: entity}, trusted=True, headers={"X-Spam-Flag": "YES"},
                attached_bytes=999, incident=True, stamp=self.stamp, config=self.config)
            self.assertEqual(data[entity["key"]]["values"], {"incoming_spam": 1})

    def test_5000_profiles_bounded_scoring_and_no_ldap(self):
        people = [Identity(name=f"UEBA Synthetic {i}") for i in range(5000)]
        Identity.objects.bulk_create(people, batch_size=500)
        addresses = [Address(email=f"synthetic-{i}@ueba-synthetic.example", identity=person, kind="internal")
                     for i, person in enumerate(people)]
        Address.objects.bulk_create(addresses, batch_size=500)
        blob = Blob.objects.create(sha="d" * 64, data=b"", size=0)
        Message.objects.create(original_sha_ref=blob, format="eml", sender="outside@example.net",
            recipients=[a.email for a in addresses], created_at=self.stamp, status="ANALYZED")
        with patch("records.ueba.timezone.now", return_value=self.stamp + timedelta(days=1)):
            self.assertEqual(collect(self.day, self.config), 1)
            self.assertEqual(UebaDaily.objects.filter(day=self.day).count(), 5000)
            publish_rows(self.day)
            self.assertEqual(score_rows(self.day, self.config), 30)
            self.assertEqual(UebaProfile.objects.filter(evaluated_day=self.day.date).count(), 30)

    def test_disable_scope_change_and_expired_final_fence(self):
        from records.models import Setting
        from records.ueba import maintain
        from records.ueba_config import KEY
        from pipeline.services import StaleAttempt
        config = {**self.config, "enabled": False}
        Setting.objects.update_or_create(pk=KEY, defaults={"value": config})
        with patch("pipeline.services.locked_current"), patch("pipeline.services.finish"), patch("records.ueba.next_day") as work:
            maintain(SimpleNamespace(pk="synthetic", token="synthetic"))
            work.assert_not_called()
        Setting.objects.filter(pk=KEY).update(value=self.config)
        with patch("pipeline.services.locked_current", side_effect=[None, StaleAttempt("expired")]), \
                patch("records.ueba.with_registry", side_effect=lambda c: {**c, "scope_valid": True}), \
                patch("pipeline.services.finish") as finish:
            with self.assertRaises(StaleAttempt):
                maintain(SimpleNamespace(pk="synthetic", token="expired"))
            finish.assert_not_called()
        self.day.refresh_from_db()
        self.assertEqual(self.day.processed, 0)
        with patch("records.ueba.next_day") as work:
            self.assertEqual(step({**self.config, "scope_valid": False}), {"status": "disabled"})
            work.assert_not_called()

    def test_observation_drilldown_and_historical_sender_context(self):
        from records.ueba_views import message_context, profile_message_ids
        first = self.message(10)
        self.complete()
        profile = UebaProfile.objects.get(identity=self.person)
        other = Identity.objects.create(name="Replacement Synthetic")
        self.address.identity = other
        self.address.save(update_fields=["identity"])
        request = RequestFactory().get("/messages/", {"ueba_profile": profile.pk})
        request.user = SimpleNamespace(has_perm=lambda _: True)
        self.assertEqual(list(profile_message_ids(request).values_list("message_id", flat=True)), [first.pk])
        with patch("records.ueba_views.configuration", return_value=self.config):
            self.assertEqual(message_context(first), [])  # one message, no manual hit
        request.user = SimpleNamespace(has_perm=lambda _: False)
        self.assertEqual(list(profile_message_ids(request)), [])

    def test_smtp_bcc_trusted_spam_and_pending_dlp_coverage(self):
        from records.models import MailEvent
        from pipeline.models import WorkItem
        message = self.message(11)
        message.sender, message.recipients = "outside@example.net", []
        message.headers = {"X-Spam-Status": "Yes, score=12"}
        message.save()
        self.config["trusted_peers"] = ["192.0.2.1"]
        MailEvent.objects.create(message=message, source="smtp", source_key="ueba-synthetic-bcc",
            envelope={"peer": "192.0.2.1", "rcpt_tos": [self.address.email, self.address.email]})
        work = WorkItem.objects.create(kind="analysis.analyze", queue="policy",
            deduplication_key="ueba-synthetic-pending", payload={"message_id": message.pk})
        self.complete()
        row = UebaDaily.objects.get(day=self.day)
        self.assertEqual(row.values["incoming_spam"], 1)
        self.assertEqual(row.values["outgoing"], 0)
        self.assertEqual(self.day.unparsed, 1)
        work.status = "DONE"; work.save()
        restart_day(self.day); self.complete()
        self.assertEqual(self.day.unparsed, 0)

    def test_unknown_address_adoption_is_once_and_forest_review_survives_recalibration(self):
        self.address.identity = None; self.address.save()
        first = self.message(12)
        self.complete()
        self.assertTrue(UebaProfile.objects.filter(key="address:" + self.address.email).exists())
        self.address.identity = self.person; self.address.save()
        restart_day(self.day); self.complete()
        row = UebaDaily.objects.get(day=self.day, profile__identity=self.person)
        self.assertEqual(row.values["outgoing"], 1)
        self.assertEqual(UebaDaily.objects.get(day=self.day, profile__kind="address").values["outgoing"], 0)
        signal = UebaSignal.objects.create(daily=row, detector="isolation_forest", engine="isolation_forest",
            score=60, status="allowed", reviewed_by="synthetic", details={"observed": {"outgoing": 1}, "raw_score": .7})
        ml = {"detector": "isolation_forest", "engine": "isolation_forest", "score": 61,
              "details": {"observed": {"outgoing": 1}, "raw_score": .71}}
        self.config["forest_enabled"] = True
        self.day.score_after = 0
        with patch("records.ueba.forest_signals", return_value=([ml], {"status": "ready"})):
            score_rows(self.day, self.config)
        signal.refresh_from_db()
        self.assertEqual(signal.status, "allowed")
        self.assertEqual(signal.reviewed_by, "synthetic")

    def test_empty_day_and_repair_are_distinct(self):
        now = self.stamp + timedelta(days=1)
        with patch("records.ueba.timezone.now", return_value=now):
            result = step(self.config, now)
            self.assertEqual(result["status"], "complete")
            self.day.refresh_from_db()
            self.assertTrue(self.day.closed)
            self.assertEqual(self.day.processed, 0)
            late = self.message(70)
            restart_day(self.day)
            self.complete()
            self.assertEqual(UebaDaily.objects.get(day=self.day).values["outgoing"], 1)
            late.delete()
            restart_day(self.day)
            self.assertEqual(step(self.config, now)["status"], "publishing")
            self.assertFalse(self.day.observations.exists())
            self.assertEqual(step(self.config, now)["status"], "scoring")
            self.assertEqual(UebaDaily.objects.get(day=self.day).values["outgoing"], 0)
            self.assertEqual(step(self.config, now)["status"], "scoring")
            self.assertEqual(step(self.config, now)["status"], "complete")
            self.day.refresh_from_db()
            self.assertEqual(self.day.stage, "complete")

    def test_progress_fragment_tracks_actual_job_and_generation(self):
        from records.ueba_views import dashboard, processing_state
        from pipeline.models import WorkItem

        now = self.stamp.replace(tzinfo=None)
        self.message(71)
        self.day.stage = "publishing"
        self.day.save()
        job = WorkItem.objects.create(kind="maintenance.ueba", queue="maintenance",
            status="RUNNING", deduplication_key="ueba-progress", deadline=now + timedelta(minutes=2))
        request = RequestFactory().get("/ueba/?tab=state&progress=1&generation=1")
        request.user = SimpleNamespace(is_authenticated=True, has_perm=lambda perm: True)
        with patch("records.ueba_views.configuration", return_value=self.config), patch(
                "records.ueba_views.timezone.now", return_value=now):
            response = dashboard(request)
            self.assertContains(response, "Публикация агрегатов")
            self.assertContains(response, "every 10s")
            self.assertContains(response, "generation=1")
            self.assertNotContains(response, "Завершён")
            self.assertNotContains(response, "mice-content")
            request.user.has_perm = lambda perm: False
            self.assertEqual(dashboard(request).status_code, 403)
        job.status = "DEAD"
        job.save()
        self.assertEqual(processing_state(self.config, 1, now)["job_status"], "Ошибка")
        job.status = "DONE"
        job.save()
        self.day.stage, self.day.unparsed = "complete", 1
        self.day.save()
        self.assertEqual(processing_state(self.config, 1, now)["complete_days"], 0)
        self.day.unparsed = 0
        self.day.save()
        self.assertEqual(processing_state(self.config, 1, now)["job_status"], "Завершено")
        self.assertEqual(processing_state({**self.config, "enabled": False}, 1, now)["job_status"], "Отключено")

    def test_empty_tail_still_publishes_full_batch(self):
        self.message(72)
        with patch("records.ueba.COLLECT_BATCH", 1):
            self.assertEqual(collect(self.day, self.config), 1)
            self.assertEqual(self.day.stage, "collecting")
            self.assertEqual(collect(self.day, self.config), 0)
            self.assertEqual(self.day.stage, "publishing")
            self.assertEqual(self.day.processed, 1)
