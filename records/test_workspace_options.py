import re
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from pipeline.mail_exclusions import KEY, PEERS_KEY, intake_match, trusted_peers
from records.search_terms import address_pattern, split_search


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
