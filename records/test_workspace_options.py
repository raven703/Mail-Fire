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
