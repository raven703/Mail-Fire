import logging
import signal
from threading import Event

from django.core.management.base import BaseCommand
from django.db import close_old_connections

from mice.celery import app
from pipeline.publisher import declare_topology, publish_one
from pipeline.services import recover

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Publish committed dispatch intents with confirms; no domain work execution."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true")

    def handle(self, *args, **options):
        stopping = Event()

        def request_stop(signum, frame):
            stopping.set()

        # Do not interrupt an in-flight publish/DB transaction. Finish it,
        # then exit before claiming another intent or entering another cycle.
        previous = {}
        try:
            for sig in (signal.SIGTERM, signal.SIGINT):
                previous[sig] = signal.signal(sig, request_stop)
            while not stopping.is_set():
                try:
                    close_old_connections()
                    recover()
                    if stopping.is_set():
                        return
                    with app.connection_for_write() as connection:
                        connection.ensure_connection(max_retries=1)
                        if stopping.is_set():
                            return
                        declare_topology(connection)
                        while not stopping.is_set() and publish_one(connection):
                            pass
                except Exception:
                    logger.exception("Outbox publisher failed; committed intents retained")
                    if options["once"]:
                        raise
                if options["once"]:
                    return
                stopping.wait(1)
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)
