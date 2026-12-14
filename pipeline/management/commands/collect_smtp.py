import logging
import signal
import ssl
import threading
import time
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import close_old_connections

from pipeline.smtp import Collector
from pipeline.smtp_config import STATUS_KEY, configuration
from records.models import Setting

logger = logging.getLogger(__name__)


def tls_context():
    directory = Path(settings.MICE_SMTP_TLS_DIRECTORY)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(directory / "cert.pem", directory / "key.pem")
    return context


def report(**state):
    Setting.objects.update_or_create(pk=STATUS_KEY, defaults={"value": {"at": time.time(), **state}})


class Command(BaseCommand):
    help = "Collect allowlisted SMTP BCC mail with durable acceptance (not an SMTP relay)."

    def add_arguments(self, parser):
        parser.add_argument("--host", default="127.0.0.1")
        parser.add_argument("--port", type=int, default=2525)

    def handle(self, *args, **options):
        from pipeline.smtp_protocol import IntakeController

        stop = threading.Event()
        previous = {sig: signal.signal(sig, lambda *_: stop.set()) for sig in (signal.SIGINT, signal.SIGTERM)}
        controller = None
        active = None

        def stop_listener():
            nonlocal controller, active
            if controller is not None:
                controller.stop(no_assert=True)
            controller = None
            active = None

        try:
            while not stop.is_set():
                close_old_connections()
                try:
                    config = configuration()
                    wanted = (config["starttls"], config["max_bytes"])
                    if active != wanted:
                        stop_listener()
                        context = tls_context() if config["starttls"] else None
                        controller = IntakeController(
                            Collector(), hostname=options["host"], port=options["port"],
                            data_size_limit=config["max_bytes"], decode_data=False,
                            tls_context=context, require_starttls=config["starttls"],
                        )
                        controller.start()
                        active = wanted
                        self.stdout.write("SMTP collector ready")
                    report(listening=True, enabled=config["enabled"], starttls=active[0],
                           max_bytes=active[1], error="")
                except Exception as exc:
                    # Fail closed: never fall back to plaintext or stale policy.
                    stop_listener()
                    logger.warning("SMTP collector not ready: %s", type(exc).__name__)
                    try:
                        report(listening=False, enabled=False, starttls=False,
                               error="Проверьте настройки SMTP, сертификат/ключ, порт и доступ к БД.")
                    except Exception:
                        logger.warning("SMTP status unavailable")
                finally:
                    close_old_connections()
                stop.wait(5)
        finally:
            stop_listener()
            try:
                report(listening=False, enabled=False, starttls=False, error="")
            except Exception:
                pass
            finally:
                close_old_connections()
                for sig, handler in previous.items():
                    signal.signal(sig, handler)
