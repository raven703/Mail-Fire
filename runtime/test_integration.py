"""Run inside the disposable Runtime web container; no production connections."""
import json
import os
import time
import urllib.request
from pathlib import Path

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'mice.settings')
import django
django.setup()
from django.db import connection
from mice.celery import app
from kombu import Connection, Exchange, Queue, Producer


def main():
    assert os.getuid() == 10001
    status = Path('/proc/self/status').read_text()
    assert 'CapEff:\t0000000000000000' in status and 'NoNewPrivs:\t1' in status
    assert not os.access('/app', os.W_OK)
    assert connection.settings_dict['HOST'] == 'runtime-test-db'
    with connection.cursor() as cursor:
        cursor.execute('SELECT 1, version()')
        row = cursor.fetchone()
        assert row[0] == 1 and 'PostgreSQL' in row[1]
        cursor.execute("SELECT extname FROM pg_extension WHERE extname='vector'")
        assert cursor.fetchone() == ('vector',)
    with urllib.request.urlopen('http://127.0.0.1:8000/api/health') as response:
        assert response.status == 200 and json.load(response)['status'] == 'ok'
    broker = os.environ['MICE_BROKER_URL']
    assert '@runtime-test-rabbit:' in broker
    with Connection(broker) as conn:
        exchange = Exchange('runtime-test', type='direct', durable=False, auto_delete=True)
        queue = Queue('runtime-test-roundtrip', exchange, routing_key='test', durable=False, auto_delete=True)
        bound = queue(conn)
        bound.declare()
        Producer(conn).publish({'test': 'runtime'}, exchange=exchange, routing_key='test', serializer='json')
        message = bound.get()
        assert message.payload == {'test': 'runtime'}
        message.ack()
        bound.delete()
    replies = None
    for _ in range(20):
        replies = app.control.ping(timeout=2)
        if replies:
            break
        time.sleep(1)
    assert replies and any('pong' == x.get('ok') for reply in replies for x in reply.values()), replies
    print(json.dumps({'postgresql': row[1], 'pgvector': True, 'http_health': True,
                      'rabbitmq_roundtrip': True, 'celery_worker_ping': replies,
                      'nonroot': True, 'no_capabilities': True, 'no_new_privileges': True}))


if __name__ == '__main__':
    main()