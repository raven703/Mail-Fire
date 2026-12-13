from datetime import timedelta
from django.test import TestCase, SimpleTestCase
from django.utils import timezone
from identity.models import User
from records.models import Blob, Incident, MailEvent, Message
from records.analytics_dashboard import cohort, direction_rows, flow_counts, snapshot, statistics

class AnalyticsDashboardTests(TestCase):
    def setUp(self):
        self.now = timezone.now()
        self.user = User.objects.create_superuser("dashboard-admin", "test-password-long")
        self.client.force_login(self.user)
        session = self.client.session
        session["mice_access_version"] = self.user.access_version
        session.save()

    def mail(self, key, status="ANALYZED", risk=None, direction="INBOUND"):
        blob = Blob.objects.create(sha=("%064x" % key), data=b"mail", size=4)
        mail = Message.objects.create(original_sha_ref=blob, format="eml", status=status,
                                      subject="SECRET ORIGINAL", created_at=self.now-timedelta(minutes=1))
        event = MailEvent.objects.create(message=mail, source="test", source_key=str(key), direction=direction)
        if risk is not None:
            Incident.objects.create(message=mail, event=event, risk=risk, findings=[], policy_hits=[],
                                    created_at=mail.created_at)
        return mail

    def test_flow_is_disjoint_and_delivery_not_double_counted(self):
        one = self.mail(1, risk=80)
        MailEvent.objects.create(message=one, source="test", source_key="duplicate", direction="OUTBOUND")
        self.mail(2, direction="INTERNAL")
        self.mail(3, status="FAILED", risk=75)
        self.mail(4, status="PENDING")
        rows=cohort(self.now-timedelta(days=1), self.now)
        f=flow_counts(rows)
        self.assertEqual((f["total"],f["analyzed"],f["high"],f["no_incident"],f["incomplete"],f["pending"]),(4,2,1,1,1,1))
        self.assertEqual(sum(r["count"] for r in direction_rows(rows)),4)

    def test_live_and_overview_are_separate_and_live_is_redacted(self):
        self.mail(1, risk=90)
        response=self.client.get("/analytics/?live_data=1")
        self.assertEqual(response.status_code,200)
        self.assertEqual(response["Cache-Control"],"no-store")
        self.assertNotContains(response,"SECRET ORIGINAL")
        self.assertContains(self.client.get("/analytics/?tab=live"),"data-live-screen")
        self.assertNotContains(self.client.get("/overview/"),"data-live-screen")
        self.assertEqual(self.client.get("/analytics/?export=summary").status_code,200)

    def test_historical_policy_hits_excluded(self):
        mail=self.mail(1,risk=80)
        Incident.objects.filter(message=mail).update(policy_hits=[
            {"active":True,"name":"current","findings":[{"category":"PHONE"}]},
            {"active":False,"name":"old","findings":[{"category":"OTHER"}]}])
        data=statistics(self.now-timedelta(days=1),self.now)
        self.assertEqual(data["policies"],[{"name":"current","count":1}])
        self.assertEqual([r["id"] for r in data["categories"]],["PHONE"])
