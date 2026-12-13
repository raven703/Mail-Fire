"""Database/HTTP acceptance for PR58, without browser execution."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from tempfile import TemporaryDirectory
from pathlib import Path

from django.db import close_old_connections
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from identity.models import User
from policy_engine.templatetags.versioned_static import build_revision
from records.models import Audit, Incident, ReadReceipt
from records.test_read_state import make_incident
from records.workspace import update_investigation


def login(client, user):
    client.force_login(user)
    session = client.session
    session['mice_access_version'] = user.access_version
    session.save()


class PR58HTTPTests(TestCase):
    def setUp(self):
        self.actor = User.objects.create_user('pr58-analyst', 'long-test-password', role='analyst', originals=True)
        self.other = User.objects.create_user('pr58-other', 'long-test-password', role='analyst')
        self.row = make_incident(1)
        login(self.client, self.actor)

    def test_incident_list_selection_and_assignee_layout(self):
        response = self.client.get('/incidents/')
        html = response.content.decode()
        body = html.split('<tbody>')[1].split('</tbody>')[0]
        cells = body.split('<td')[1:]
        self.assertIn('name="incident_ids"', cells[0])
        self.assertIn('incident-date-cell', cells[1])
        self.assertIn('incident-subject', cells[2])
        self.assertLess(html.index('title="Сначала старые"'), html.index('incident-title-column'))
        self.assertContains(response, 'Дата: сначала старые')
        self.assertNotIn('Не назначен', cells[2])
        self.assertIn('incident-assignee', cells[-1])
        self.assertIn('Не назначен', cells[-1])
        self.assertContains(response, 'Взять выбранные в работу')
        self.assertContains(response, 'clickable unread-row')
        self.assertContains(response, 'data-open-row')
        self.assertNotContains(response, 'single_incident')
        self.assertNotContains(response, 'incident-claim-column')
        self.assertNotContains(response, '>В работу</th>')
        self.client.post('/incidents/claim/', {'incident_ids': [self.row.pk]})
        response = self.client.get('/incidents/')
        body = response.content.decode().split('<tbody>')[1].split('</tbody>')[0]
        self.assertNotIn('name="incident_ids"', body)
        status = body.split('incident-assignee')[1]
        self.assertIn(self.actor.username, status)
        self.assertFalse(ReadReceipt.objects.exists())

    def test_incident_actions_only_in_header_toolbar(self):
        response = self.client.get(f'/incidents/{self.row.pk}/')
        html = response.content.decode()
        header = html.split('class="detail-heading"')[1].split('</header>')[0]
        self.assertIn('detail-toolbar', header)
        self.assertIn('data-workspace-back', header)
        # Help text legitimately repeats action names; count actual controls,
        # not prose in the hidden help dialog.
        from html.parser import HTMLParser

        class ActionControls(HTMLParser):
            def __init__(self):
                super().__init__()
                self.controls = []
                self.current = None

            def handle_starttag(self, tag, attrs):
                if tag in ('a', 'button'):
                    self.current = []

            def handle_data(self, data):
                if self.current is not None:
                    self.current.append(data)

            def handle_endtag(self, tag):
                if tag in ('a', 'button') and self.current is not None:
                    self.controls.append(''.join(self.current).strip())
                    self.current = None

        controls = ActionControls()
        controls.feed(html)
        for label in ('Взять в работу', 'Назначить аналитика', 'Изменить решение'):
            self.assertIn(label, header)
            self.assertEqual(controls.controls.count(label), 1)
        self.assertNotContains(response, 'incident-actions-panel')
        self.assertEqual(self.client.post(f'/incidents/{self.row.pk}/', {'action': 'claim'}).status_code, 302)
        response = self.client.get(f'/incidents/{self.row.pk}/')
        controls = ActionControls()
        controls.feed(response.content.decode())
        self.assertNotIn('Взять в работу', controls.controls)
        observer = User.objects.create_user('layout-observer', role='observer')
        login(self.client, observer)
        response = self.client.get(f'/incidents/{self.row.pk}/')
        self.assertContains(response, 'data-workspace-back')
        self.assertNotContains(response, '?edit=assignee')
        self.assertNotContains(response, '?edit=decision')

    def test_message_toolbar_preserves_permissions_and_availability(self):
        from django.template.loader import render_to_string
        from types import SimpleNamespace
        for state in ('ANALYZED', 'PARTIAL', 'FAILED', 'PROCESSING', 'RETRYING'):
            for investigate, originals in ((True, True), (True, False), (False, True), (False, False)):
                with self.subTest(state=state, investigate=investigate, originals=originals):
                    html = render_to_string('records/message.html', {
                        'message': self.row.message,
                        'processing': SimpleNamespace(state=state),
                        'perms': {'identity': {'investigate': investigate, 'view_originals': originals}},
                        'reanalysis_token': 'test-token',
                    })
                    header = html.split('<header>')[1].split('</header>')[0]
                    self.assertIn('detail-toolbar', header)
                    self.assertIn('data-workspace-back', header)
                    self.assertEqual(html.count('Переоценить политики'), int(investigate))
                    self.assertEqual(html.count('Скачать оригинал'), int(originals))
                    self.assertNotIn('message-actions', html)
                    if investigate:
                        self.assertIn('Переоценить политики', header)
                        forms = header.split('<form')[1:]
                        self.assertEqual(' disabled' in forms[0].split('</button>')[0], state not in ('ANALYZED', 'PARTIAL'))
                        self.assertEqual(' disabled' in forms[1].split('</button>')[0], state in ('PROCESSING', 'RETRYING'))
                        self.assertIn('test-token', forms[1])
                        self.assertIn('Повторить анализ' if state in ('FAILED', 'PARTIAL') else 'Полный переанализ', forms[1])
                    if originals:
                        self.assertIn('hx-boost="false" download', header)

    def test_bulk_claim_count_filters_and_receipts(self):
        closed, occupied = make_incident(2), make_incident(3)
        closed.status = 'CLOSED'
        closed.save(update_fields=['status'])
        occupied.assignee_ref_id = self.other.pk
        occupied.save(update_fields=['assignee_ref'])
        response = self.client.post('/incidents/claim/?category=A&category=B&page=2',
                                    {'incident_ids': [self.row.pk, self.row.pk, closed.pk, occupied.pk]})
        self.assertEqual(response.status_code, 302)
        self.assertIn('category=A&category=B&page=2', response.url)
        self.assertEqual(self.client.session['incident_claim_notice'], {'claimed': 1, 'skipped': 2})
        self.row.refresh_from_db()
        self.assertEqual((self.row.assignee_ref_id, self.row.status), (self.actor.pk, 'REVIEW'))
        self.assertEqual(Audit.objects.filter(target=self.row.pk, action='incident_decision').count(), 1)
        self.assertFalse(ReadReceipt.objects.exists())
        response = self.client.get('/incidents/my-work-count/')
        self.assertEqual(response.content, b'1')
        self.assertEqual(set(response['Cache-Control'].split(', ')), {'private', 'no-store'})
        login(self.client, self.other)
        self.assertEqual(self.client.get('/incidents/my-work-count/').content, b'1')

    def test_claim_limit_permission_csrf_and_method(self):
        response = self.client.post('/incidents/claim/', {'incident_ids': [str(i) for i in range(51)]})
        self.assertEqual(response.status_code, 302)
        self.assertIn('error', self.client.session['incident_claim_notice'])
        self.assertEqual(self.client.get('/incidents/claim/').status_code, 405)
        csrf = Client(enforce_csrf_checks=True)
        login(csrf, self.actor)
        self.assertEqual(csrf.post('/incidents/claim/', {'incident_ids': [self.row.pk]}).status_code, 403)
        observer = User.objects.create_user('pr58-observer', role='observer')
        login(self.client, observer)
        self.assertEqual(self.client.post('/incidents/claim/', {'incident_ids': [self.row.pk]}).status_code, 403)
        self.assertEqual(self.client.get('/incidents/my-work-count/').status_code, 403)
        self.assertFalse(ReadReceipt.objects.exists())

    def test_my_work_all_dates_default_assignee_and_row_markers(self):
        response = self.client.get(f'/incidents/{self.row.pk}/?edit=assignee')
        self.assertEqual(response.context['form'].initial['assignee'], self.actor.pk)
        update_investigation(self.actor, self.row.pk, claim=True)
        Incident.objects.filter(pk=self.row.pk).update(created_at=timezone.now() - timedelta(days=100))
        self.assertEqual(self.client.get('/incidents/').context['page'].paginator.count, 0)
        response = self.client.get('/incidents/?scope=mine')
        self.assertEqual(response.context['page'].paginator.count, 1)
        self.assertContains(response, 'data-open-row')
        self.assertContains(response, 'data-row-link')
        self.assertNotContains(response, 'clickable unread-row')
        response = self.client.get('/messages/')
        self.assertContains(response, 'unread-row')
        self.assertContains(response, 'data-open-row')

    def test_build_revision_comes_from_embedded_file(self):
        with TemporaryDirectory(dir='/home/user/Mice') as directory:
            with override_settings(BASE_DIR=Path(directory)):
                self.assertEqual(build_revision(), '')
                Path(directory, '.mice-build-revision').write_text('a' * 40)
                self.assertEqual(build_revision(), 'a' * 40)
                Path(directory, '.mice-build-revision').write_text('<script>')
                self.assertEqual(build_revision(), '')


class ConcurrentClaimsTests(TransactionTestCase):
    def test_only_one_analyst_can_claim(self):
        users = [User.objects.create_user(f'claim-{i}', role='analyst') for i in range(2)]
        row = make_incident(1)
        barrier = Barrier(2)

        def claim(user):
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                update_investigation(user, row.pk, claim=True)
                return True
            except ValueError:
                return False
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            result = list(pool.map(claim, users))
        self.assertEqual(sorted(result), [False, True])
        row.refresh_from_db()
        self.assertEqual(row.status, 'REVIEW')
        self.assertEqual(Audit.objects.filter(target=row.pk).count(), 1)
        self.assertFalse(ReadReceipt.objects.exists())