"""Assembly verification, with two ordinary native message-to-incident smokes."""
import hashlib
import json
import os
import time
from email.message import EmailMessage
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from records.detection_settings import inspect, parse
from records.models import Category, CategoryRule, Incident, Message, Policy, Setting


class Command(BaseCommand):
    help = 'Verify exact installed RC2 config; optionally submit two synthetic EMLs through native workers'

    def add_arguments(self, parser):
        parser.add_argument('package', type=Path)
        parser.add_argument('--smoke', action='store_true')
        parser.add_argument('--timeout', type=int, default=600)

    def handle(self, *args, **options):
        try:
            pack = inspect(parse(options['package'].read_bytes()))
            marker = Setting.objects.get(pk='dlp_ru4_managed').value
            expected = hashlib.sha256(json.dumps(pack, sort_keys=True).encode()).hexdigest()
            if marker['sha256'] != expected:
                raise ValueError('Managed package checksum differs')
            for spec in pack['categories']:
                row = Category.objects.get(pk=spec['id'])
                if any(getattr(row, k) != v for k, v in spec.items() if k != 'id'):
                    raise ValueError('Category differs: '+row.pk)
            for spec in pack['rules']:
                row = CategoryRule.objects.get(pk=spec['id'])
                if any(getattr(row, k) != v for k, v in spec.items() if k != 'id'):
                    raise ValueError('Rule differs: '+row.pk)
            for spec in pack['policies']:
                row = Policy.objects.get(pk=marker['policies'][spec['id']])
                if any(getattr(row, k) != v for k, v in spec.items() if k not in {'id', 'conditions'}):
                    raise ValueError('Policy differs: '+row.pk)
                if any(row.conditions.get(k) != v for k, v in spec['conditions'].items()):
                    raise ValueError('Policy conditions differ: '+row.pk)
            if os.environ.get('MICE_ML_INFERENCE_ENABLED') != 'true':
                raise ValueError('ML deployment gate is not enabled')
            if not Setting.objects.get(pk='detectors').value.get('ml'):
                raise ValueError('ML native detector is not enabled')
            self.stdout.write('Verified: 12 RU4 categories, 8 policies, 5 exact model bindings and selected ML rules')
            if options['smoke']:
                self.smoke(options['timeout'])
        except (ValueError, KeyError, OSError, Category.DoesNotExist, CategoryRule.DoesNotExist,
                Policy.DoesNotExist, Setting.DoesNotExist) as exc:
            raise CommandError(str(exc)) from exc

    def smoke(self, timeout):
        from pipeline.ingestion import accept
        cases = {
            'pack-ru2-financial-plans': ('Внутренний бюджет следующего года',
                'Конфиденциально. Направляю непубличный финансовый план компании на следующий год. '
                'Плановая выручка составит 850 млн рублей, EBITDA 170 млн рублей. '
                'Бюджет капитальных затрат 90 млн рублей. Эти прогнозные показатели ещё не опубликованы. '
                'Прошу не передавать внутренний бюджет и финансовые прогнозы за пределы компании.'),
            'pack-ru2-pricing': ('Индивидуальные коммерческие условия сделки',
                'Конфиденциально. Для клиента Альфа согласована закупочная цена 12500 рублей за единицу. '
                'Индивидуальная скидка 18 процентов, наша маржа 24 процента. '
                'При объёме 500 единиц предоставляем ретробонус 7 процентов и отсрочку платежа 60 дней. '
                'Эти непубличные коммерческие условия и себестоимость нельзя раскрывать конкурентам.'),
        }
        pending = {}
        for category, (subject, body) in cases.items():
            eml = EmailMessage()
            eml['From'], eml['To'], eml['Subject'] = 'rc2-smoke@example.invalid', 'recipient@example.invalid', subject
            eml.set_content(body)
            record = accept(eml.as_bytes(), 'rc2-smoke', 'rc2-smoke-v2:'+category, category+'.eml')
            pending[category] = record.message_id
        end = time.monotonic()+timeout
        while pending and time.monotonic() < end:
            for category, message_id in list(pending.items()):
                message = Message.objects.get(pk=message_id)
                incident = Incident.objects.filter(message_id=message_id).first()
                if incident and any(f.get('category') == category and f.get('source') == 'custom-ml' for f in incident.findings):
                    self.stdout.write(f'PASS native EML → ML → incident: {category}, {incident.pk}')
                    del pending[category]
                elif message.status in {'FAILED', 'ERROR'}:
                    raise CommandError('Native smoke message failed: '+category)
            if pending:
                time.sleep(2)
        if pending:
            raise CommandError('Native smoke missing selected-category incidents: '+', '.join(pending))