from unittest.mock import patch
import signal

from django.test import SimpleTestCase
from pipeline.management.commands import publish_outbox as publisher


class PublisherShutdownTests(SimpleTestCase):
    def test_signal_finishes_current_publish_without_claiming_another(self):
        for sig in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(signal=sig):
                self.check_signal_finishes_current_publish(sig)

    def check_signal_finishes_current_publish(self, sig):
        with patch.object(publisher, "close_old_connections"), \
             patch.object(publisher, "recover") as recover, \
             patch.object(publisher.app, "connection_for_write"), \
             patch.object(publisher, "declare_topology"), \
             patch.object(publisher, "publish_one") as publish:
            def finish_current(connection):
                signal.raise_signal(sig)
                return True
            publish.side_effect = finish_current
            before = signal.getsignal(sig)
            publisher.Command().handle(once=False)
            self.assertEqual(signal.getsignal(sig), before)
        recover.assert_called_once()
        publish.assert_called_once()

    def test_signal_during_recovery_does_not_open_broker_connection(self):
        with patch.object(publisher, "close_old_connections"), \
             patch.object(publisher, "recover", side_effect=lambda: signal.raise_signal(signal.SIGTERM)), \
             patch.object(publisher.app, "connection_for_write") as connect:
            publisher.Command().handle(once=False)
        connect.assert_not_called()
