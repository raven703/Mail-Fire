# MICE Test Lab

Отдельный инструмент функциональной проверки, **не нагрузочный тест**.
Не меняет production-код, схемы, настройки или контейнеры; не очищает данные.
Не запускайте старый `smtp_benchmark.py --apply`: он удаляет данные.

## Статус реализации

Реализованы генерация 50/5000 EML, справочник 100 сотрудников, SMTP BCC-копии,
журнал с возобновлением, read-only снимок/наблюдение и метрики категорий.
Дополнительные результаты сохраняются как evidence, но наличие evidence **не
означает успешной функциональной проверки**. Автоматические assertions для UI,
прав доступа, аналитики, повторного анализа, уведомлений, связей, многодневной
UEBA и всех индивидуальных движков пока не реализованы. Они явно перечислены
в отчёте как непроверенные. Это основа Test Lab, не полная приёмка MICE.

## Зависимости и запуск

Используйте существующую Python-среду проекта: стандартная библиотека плюс
подтверждённые зависимости MICE `pymupdf`, `python-docx`, `openpyxl`,
`python-pptx`, `pillow` и шрифт `DejaVuSans.ttf` (включён в образ parser). Не устанавливайте новые зависимости в рабочие контейнеры.
Примеры ниже выполняются из `/home/user/Mice`; пути артефактов абсолютные.
Артефакты хранить только в `/home/user/Mice/tools/test-lab/runs/` (игнорируется Git).

```bash
mkdir -p /home/user/Mice/tools/test-lab/runs
python /home/user/Mice/tools/test-lab/lab.py snapshot \
  --output /home/user/Mice/tools/test-lab/runs/snapshot.json
```

Снимок читает категории, правила, политики, модели и ограниченный список
настроек в транзакции `REPEATABLE READ READ ONLY`. Не экспортирует окружение,
интеграции, бинарные модели, пароли. Вложенные поля секретов редактируются.
Произвольный пользовательский текст правил всё равно нужно проверить перед
передачей снимка третьим лицам. Для явно выбранного существующего контейнера
допустимо `--service container:mice-web-1` вместо Compose-сервиса `web`.

## Независимый эталон

Перед генерацией создайте `runs/plan.json` по реальным категориям/политикам
снимка. Не используйте фактические результаты прогона для разметки.

```json
{
  "snapshot_sha256": "SHA256 канонического JSON снимка",
  "dlp": [
    {
      "text": "Синтетический текст конкретного нарушения, проверенный экспертом",
      "categories": ["реальный активный код категории из снимка"],
      "incident": true,
      "policy_ids": ["реальный идентификатор политики из снимка"]
    }
  ]
}
```

Для вычисления хеша используйте `lab.digest(lab.canonical(snapshot))`;
канонизация — `json.dumps(..., ensure_ascii=False, sort_keys=True,
separators=(',', ':')).encode()`. План обязан учитывать направление, отправителя,
порог риска, число объектов, AND/OR, исключения, теневые/отключённые политики,
активность правил и моделей. Инструмент проверяет существование кодов, но
**не доказывает правильность экспертного решения**. Нужны разные DLP-шаблоны
с синтетическими ПДн и контрольными отрицательными примерами. Сейчас обычные,
технические, spam и behavior письма имеют ожидаемый пустой набор DLP — проверьте
это по своей конфигурации до отправки (например, правила на email/URL могут
срабатывать и на обычную переписку). Сам по себе сценарий `dlp` не гарантирует
инцидент при текущих настройках.

```bash
python /home/user/Mice/tools/test-lab/lab.py generate \
  --snapshot /home/user/Mice/tools/test-lab/runs/snapshot.json \
  --plan /home/user/Mice/tools/test-lab/runs/plan.json \
  --seed 20261219 --count 50 \
  --output /home/user/Mice/tools/test-lab/runs/pilot
python /home/user/Mice/tools/test-lab/lab.py validate /home/user/Mice/tools/test-lab/runs/pilot
```

Полный корпус: та же команда с `--count 5000` и новым выходным каталогом.
Распределение полного корпуса — 3500/750/250/250/250, пилота — 35/7/3/3/2.
EML и manifest содержат стабильные ID, заголовки цепочек и синтетические адреса
на `.invalid`. BCC отсутствует в MIME и сохраняется отдельно в manifest;
скрытый исходный BCC нельзя восстановить из реальной BCC-копии.
Получатель SMTP-конверта — только `lab-<run>-<index>@benchmark.invalid`.

Вложения: PDF, DOCX, XLSX, PPTX, PNG, растровый PDF, ZIP, вложенный EML,
намеренно повреждённый PDF, зашифрованный PDF (пароль `test-lab-only`).
Никаких макросов, вредоносных программ, EICAR или действующих фишинговых сайтов.
Парольный PDF использует случайную соль штатной библиотеки: его байты могут
отличаться при одинаковом seed; структурная разметка и остальные шаблоны
воспроизводимы. Не выдавайте это за полностью побайтово воспроизводимый корпус.

## Отправка только в согласованную тестовую среду

До отправки подтвердите, что это штатный SMTP-приёмник тестового MICE,
не relay; уведомления направлены только в согласованные тестовые назначения.
Инструмент не изменяет TLS, SMTP allowlist и production-настройки.
Адрес примера ниже намеренно не работает: замените его согласованным адресом.

```bash
python /home/user/Mice/tools/test-lab/lab.py send /home/user/Mice/tools/test-lab/runs/pilot \
  --host test-mice.invalid --port 2525 --tls starttls \
  --approve-target test-mice.invalid:2525 --interval 1
touch /home/user/Mice/tools/test-lab/runs/pilot/PAUSE
rm /home/user/Mice/tools/test-lab/runs/pilot/PAUSE
python /home/user/Mice/tools/test-lab/lab.py resume /home/user/Mice/tools/test-lab/runs/pilot \
  --host test-mice.invalid --port 2525 --tls starttls \
  --approve-target test-mice.invalid:2525 --interval 1
```

Пауза применяется между письмами. Также можно завершить процесс и возобновить:
если он был прерван после начала SMTP, потребуется сверка неопределённой
доставки. Журнал fsync-ится до и после SMTP. Успешные письма пропускаются,
4xx повторяются с задержкой, 5xx останавливают прогон. Разрыв связи во время
DATA и незавершённая запись `sending` блокируют автоматический повтор: вручную
сопоставьте MailEvent и зафиксируйте решение в журнале, сохранив оригинал.
Не редактируйте журнал без такой сверки. Конкурентный отправитель блокируется
через flock. Повторный `send` запрещён. Цель `resume` должна совпадать.
STARTTLS/implicit TLS проверяют сертификат; `--ca` задаёт доверенный CA.
`--tls plain` допускается только если согласованная среда штатно так настроена.
SMTP AUTH — `--username` и переменная `MICE_LAB_SMTP_PASSWORD`, без AUTH на plain.

Для отдельной повторной доставки:

```bash
python /home/user/Mice/tools/test-lab/lab.py resume /home/user/Mice/tools/test-lab/runs/pilot \
  --host test-mice.invalid --port 2525 --tls starttls \
  --approve-target test-mice.invalid:2525 --duplicate ID_ИЗ_MANIFEST
```

Сравните число событий и уникальных message_id до/после; повтор не должен
создавать второе письмо/инцидент/уведомление. Это пока ручная проверка evidence.

## Наблюдение и отчёт

```bash
/home/user/Mice/monitor-performance.sh --interval 5 --no-color
python /home/user/Mice/tools/test-lab/lab.py collect /home/user/Mice/tools/test-lab/runs/pilot
python /home/user/Mice/tools/test-lab/lab.py report /home/user/Mice/tools/test-lab/runs/pilot \
  --actual /home/user/Mice/tools/test-lab/runs/pilot/actual.json
```

`collect` ничего не отправляет. При незавершённом анализе позже повторите collect,
не отправку. Изменение снимка конфигурации блокирует сравнение.
`report.json` содержит числа попыток/SMTP-accept/наблюдений/завершённых анализов,
TP/FP/FN/Precision/Recall/F1, ошибки этапов, несовпадения инцидентов и message_id.
Незавершённые письма не участвуют в метриках, знаменатель отражён отдельно.
Evidence содержит оригиналы, цепочки, рёбра, адреса, инциденты, outbox, UEBA.
Неопределённая Precision/Recall — `null`, не искусственные 100%.
Сбой сравнения — `needs-triage`, не автоматически дефект MICE.
Для окончательного отчёта эксперт разделяет дефекты MICE и ошибки разметки;
непроверенные функции остаются непроверенными.

## LDAP и UEBA

`test_directory.py` проверяет штатные `read_directory/read_plan/apply_plan`:
100 синтетических сотрудников в двух источниках (AD/OpenLDAP), алиасы,
повторный импорт и изменение атрибутов. Подменяется **только**
`ldap3.Connection` на `MOCK_SYNC`. Выполнять исключительно стандартным Django
test runner на отдельной тестовой PostgreSQL, не через shell в рабочей БД:

```bash
python /home/user/Mice/manage.py test tools.test-lab.test_directory --noinput
python -m unittest discover -s /home/user/Mice/tools/test-lab -p test_lab.py
```

Тест не наполняет справочник действующей среды. Применение синтетического
каталога в согласованной среде и сквозное сопоставление остаются отдельным шагом.
Даты заголовков не создают историческую UEBA. Корпус за один день проверяет
только поступление наблюдений и готовность профилей. Для временных сценариев
нужны изолированные тесты с контролируемыми часами и отдельной тестовой БД;
такой runner пока не реализован. Не меняйте даты в рабочей БД.

Изучены `smtp_benchmark.py`, `smtp_benchmark_db.py`, `monitor_performance.py`,
`benchmark350_live.py`, `benchmark350_calibrated_report.py`. Переиспользован
read-only observer и штатный monitor. Старый benchmark350 вызывает внутренний
accept и потому не переиспользован для подачи писем: здесь только SMTP.