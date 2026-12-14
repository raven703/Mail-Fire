from unittest.mock import patch
import signal

from django.test import SimpleTestCase
from pipeline.management.commands import publish_outbox as publisher


class PublisherShutdownTests(SimpleTestCase):
    def test_signal_finishes_current_publish_without_claiming_another(self):
        with patch.object(publisher, "close_old_connections"), \
             patch.object(publisher, "recover") as recover, \
             patch.object(publisher.app, "connection_for_write"), \
             patch.object(publisher, "declare_topology"), \
             patch.object(publisher, "publish_one") as publish:
            def finish_current(connection):
                signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
                return True
            publish.side_effect = finish_current
            before = signal.getsignal(signal.SIGTERM)
            publisher.Command().handle(once=False)
            self.assertEqual(signal.getsignal(signal.SIGTERM), before)
        recover.assert_called_once()
        publish.assert_called_once()
