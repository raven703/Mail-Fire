import re
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from pipeline.mail_exclusions import KEY, PEERS_KEY, intake_match, trusted_peers
from records.search_terms import address_pattern, split_search

from django.test import TestCase, RequestFactory, override_settings
from django.urls import reverse


class WorkspaceOptionsDatabaseTests(TestCase):
    def setUp(self):
        from identity.models import User
        self.admin = User.objects.create_user('options-admin', role='admin', originals=True)
        self.factory = RequestFactory()

    def test_workspace_preferences_merge_and_other_computer(self):
        import json
        from identity.pages import preferences
        from identity.models import User
        from records.models import Setting
        Setting.objects.create(pk='ui:' + self.admin.pk, value={
            'theme': 'dark', 'font_scale': 120, 'workspace': {'/messages/': 'q=old'},
        })
        request = self.factory.get('/api/workspace/preferences')
        request.user = self.admin
        self.assertEqual(json.loads(preferences(request).content)['workspace'], {})
        updates = [{'remember': '1', '/messages/': 'q=договор+-a.local', 'mouse': '1', 'minutes': '10'},
                   {'table.messages.layout3.1.8': '{"c1-n8":140}'},
                   {'/incidents/': 'status=NEW&category=test'}]
        for update in updates:
            request = self.factory.post('/api/workspace/preferences', {'workspace': json.dumps(update)})
            request.user = self.admin
            self.assertEqual(preferences(request).status_code, 200)
        request = self.factory.get('/api/workspace/preferences')
        request.user = self.admin
        result = json.loads(preferences(request).content)
        self.assertEqual(result['theme'], 'dark')
        self.assertEqual(result['font_scale'], 120)
        self.assertEqual(result['workspace'], {
            'remember': '1', 'mouse': '1', 'minutes': '10', 'table.messages.layout3.1.8': '{"c1-n8":140}',
        })
        self.assertEqual(Setting.objects.get(pk='ui:' + self.admin.pk).value, result)
        request.user = User.objects.create_user('other-options')
        self.assertEqual(json.loads(preferences(request).content)['workspace'], {})
        request = self.factory.post('/api/workspace/preferences', {'workspace': '{"minutes":"121"}'})
        request.user = self.admin
        self.assertEqual(preferences(request).status_code, 400)

    def test_inline_exclusion_actions(self):
        from records.mail_exclusions import page
        from records.models import Audit, Setting

        def submit(action, **fields):
            request = self.factory.post(reverse('mail-exclusions-page'), {'action': action, **fields})
            request.user = self.admin
            return page(request)

        def rules():
            return Setting.objects.get(pk=KEY).value

        self.assertEqual(submit('save', target='Example.ORG', role='sender').status_code, 302)
        rule, = rules()
        self.assertEqual((rule['kind'], rule['target'], rule['enabled']), ('domain', 'example.org', False))
        self.assertContains(submit('save', target='example.org', role='sender'), 'Такое исключение уже существует.')
        self.assertContains(submit('save', target='bad@@example.org', role='recipient'),
                            'Укажите точный адрес или домен без масок.')
        self.assertEqual(rules(), [rule])

        rule_id = rule['id']
        request = self.factory.get(reverse('mail-exclusions-page'), {'edit': rule_id})
        request.user = self.admin
        response = page(request)
        self.assertContains(response, 'id="exclusion-add"')
        self.assertContains(response, 'id="exclusion-edit"')
        self.assertContains(response, 'form="exclusion-edit"', count=4)
        self.assertNotContains(response, 'name="kind"')
        self.assertEqual(submit('save', rule_id=rule_id, target='user@Example.ORG', kind='domain',
                                role='recipient', comment='Тест', enabled='on').status_code, 302)
        self.assertEqual(rules(), [{'id': rule_id, 'role': 'recipient', 'target': 'user@example.org',
                                    'kind': 'address', 'enabled': True, 'comment': 'Тест'}])
        self.assertEqual(submit('toggle', rule_id=rule_id).status_code, 302)
        self.assertFalse(rules()[0]['enabled'])
        self.assertEqual(submit('delete', rule_id=rule_id).status_code, 302)
        self.assertEqual(rules(), [])
        self.assertEqual(Audit.objects.filter(action__startswith='mail_exclusions_').count(), 4)

    @override_settings(MICE_MAIL_EXCLUSION_TRUSTED_PEERS='192.0.2.1')
    def test_peer_save_disable_reset_and_audit(self):
        from records.mail_exclusions import page
        from records.models import Audit, Setting
        for data, expected in [({'action': 'peers', 'peers': '::1,192.0.2.2'}, '192.0.2.2,::1'),
                               ({'action': 'peers', 'peers': ''}, ''),
                               ({'action': 'environment'}, None)]:
            request = self.factory.post(reverse('mail-exclusions-page'), data)
            request.user = self.admin
            self.assertEqual(page(request).status_code, 302)
            self.assertEqual(Setting.objects.filter(pk=PEERS_KEY).values_list('value', flat=True).first(), expected)
        self.assertEqual(Audit.objects.filter(action='mail_exclusions_peers').count(), 3)

    def test_peer_permissions_and_csrf(self):
        from identity.models import User
        from django.test import Client
        from records.mail_exclusions import page
        from records.models import Setting
        request = self.factory.post(reverse('mail-exclusions-page'), {'action': 'peers', 'peers': '::1'})
        request.user = User.objects.create_user('options-observer')
        self.assertEqual(page(request).status_code, 403)
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.admin)
        self.assertEqual(client.post(reverse('mail-exclusions-page'), {'action': 'peers', 'peers': '::1'}).status_code, 403)
        self.assertFalse(Setting.objects.filter(pk=PEERS_KEY).exists())

    def test_exact_domain_filter_runs_before_pagination(self):
        from records.models import Blob, Message
        from records.messages import filtered_messages
        from django.core.paginator import Paginator
        for index, sender in enumerate(('one@a.local', 'one@a.local.org', 'one@ba.local')):
            blob = Blob.objects.create(sha=f'{index:064x}', data=b'', size=0)
            Message.objects.create(original_sha_ref=blob, format='eml', subject='договор',
                                   sender=sender, recipients=[], headers={})
        request = self.factory.get('/messages/', {'q': 'договор -a.local', 'range': 'all'})
        request.user = self.admin
        rows = filtered_messages(request)[0].order_by('sender')
        self.assertEqual(set(rows.values_list('sender', flat=True)), {'one@a.local.org', 'one@ba.local'})
        self.assertEqual(Paginator(rows, 1).count, 2)

    def test_excluding_search_on_both_lists(self):
        from records.models import Blob, Message, MailEvent, Incident
        from records.messages import filtered_messages
        from records import workspace
        from django.http import HttpResponse
        messages = []
        for index, (sender, recipients, subject) in enumerate([
            ('user@new-emaill.local', [], 'договор'),
            ('user@new-emaill.local.org', ['user@example.org'], 'договор'),
            ('user@safe.local', ['target@b.local'], 'тестовое сообщение'),
            ('user@safe.local', ['target@safe.local'], 'договор'),
        ]):
            blob = Blob.objects.create(sha=f'{index+100:064x}', data=b'', size=0)
            message = Message.objects.create(original_sha_ref=blob, format='eml', sender=sender,
                                             recipients=recipients, subject=subject, headers={})
            event = MailEvent.objects.create(message=message, source='smtp', source_key=f'options-{index}')
            Incident.objects.create(message=message, event=event, findings=[], number=index+1)
            messages.append(message.pk)
        for query, expected in [('- new-emaill.local', {1, 2, 3}),
                                ('-user@example.org', {0, 2, 3}),
                                ('договор -new-emaill.local -b.local', {1, 3}),
                                ('-"тестовое сообщение"', {0, 1, 3})]:
            with self.subTest(query=query):
                request = self.factory.get('/messages/', {'q': query, 'range': 'all'})
                request.user = self.admin
                self.assertEqual(set(filtered_messages(request)[0].values_list('pk', flat=True)),
                                 {messages[i] for i in expected})
                request = self.factory.get('/incidents/', {'q': query, 'range': 'all'})
                request.user, request.session = self.admin, {}
                with patch.object(workspace, 'render', return_value=HttpResponse()) as render:
                    workspace.incidents.__wrapped__.__wrapped__(request)
                page = render.call_args.args[2]['page']
                self.assertEqual({row.message_id for row in page}, {messages[i] for i in expected})
        request = self.factory.get('/incidents/', {'q': 'INC-001', 'range': 'all'})
        request.user, request.session = self.admin, {}
        with patch.object(workspace, 'render', return_value=HttpResponse()) as render:
            workspace.incidents.__wrapped__.__wrapped__(request)
        self.assertEqual([row.message_id for row in render.call_args.args[2]['page']], [messages[0]])
        self.admin.originals = False
        request = self.factory.get('/messages/', {'q': '-user@example.org', 'range': 'all'})
        request.user = self.admin
        self.assertEqual(filtered_messages(request)[0].count(), 4)


class WorkspaceOptionsTests(unittest.TestCase):
    def test_search_terms(self):
        self.assertEqual(split_search('INC-001 - new-emaill.local -a@b.ru -"два слова"'),
                         ('INC-001', ['new-emaill.local', 'a@b.ru', 'два слова']))
        self.assertEqual(split_search('заказ 2-3'), ('заказ 2-3', []))
        self.assertEqual(split_search('-a.test -b.test -a.test'), ('', ['a.test', 'b.test']))

    def test_addresses(self):
        domain = re.compile(address_pattern('new-emaill.local'), re.I)
        self.assertRegex('["user@NEW-EMAILL.local"]', domain)
        self.assertNotRegex('user@anew-emaill.local', domain)
        self.assertNotRegex('user@new-emaill.local.org', domain)
        addr = address_pattern('a+b@test.org')
        self.assertRegex('["a+b@test.org"]', addr)
        self.assertNotRegex('ba+b@test.org', addr)

    def test_peer_validation(self):
        for value in ('*', '192.0.2.0/24', 'localhost', '192.0.2.1,invalid'):
            self.assertFalse(trusted_peers(value))
        self.assertEqual(len(trusted_peers('192.0.2.1, ::1')), 2)

    def test_peer_override_and_reset(self):
        settings = SimpleNamespace(MICE_MAIL_EXCLUSION_TRUSTED_PEERS='192.0.2.1')
        objects = Mock()
        with patch.dict('sys.modules', {'django.conf': SimpleNamespace(settings=settings),
                                       'records.models': SimpleNamespace(Setting=SimpleNamespace(objects=objects))}), \
                patch('pipeline.mail_exclusions.choose') as choose:
            for config, expected in [({}, '192.0.2.1'), ({PEERS_KEY: '::1'}, '::1'),
                                     ({PEERS_KEY: ''}, ''), ({}, '192.0.2.1')]:
                objects.filter.return_value.values_list.return_value = [(KEY, []), *config.items()]
                intake_match(b'', 'smtp', {})
                self.assertEqual(choose.call_args.args[-1], trusted_peers(expected))
