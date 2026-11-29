# RC2: автоматическая сборка настроенного MICE

Release: `mice-detection-20261129-rc2`. Ветка `feature/mice-trainer`, существующий
PR #29. RC1 не изменяется. Точная ревизия записана в `SOURCE-REVISION.txt`.

## Одна команда на втором ПК

Необходимы Linux, Bash, Git, curl, sha256sum, flock, Docker Engine с Compose,
доступ к Docker и существующий файл deployment-секретов. Это штатные
предпосылки развёртывания, не настройка через UI. Пароли не генерируются и
не публикуются. В `.env` должны быть `DJANGO_SECRET_KEY`, `MICE_DB_PASSWORD`,
`MICE_RABBIT_PASSWORD` (URL-safe), `ADMIN_PASSWORD` (минимум 16 символов),
штатные hostname/cookie-настройки. Для обновления существующей установки
укажите её Compose project name: по умолчанию `mice`. Нельзя указывать иной
проект для существующей БД: это создаст отдельное развёртывание.

```bash
curl --fail --location --output ./install_detection_rc2.sh \
  https://raw.githubusercontent.com/raven703/Mail-Fire/main/scripts/install_detection_rc2.sh
MICE_ENV_FILE=/absolute/path/to/existing/.env \
MICE_RC2_DIRECTORY=/absolute/path/to/mice-rc2 \
MICE_COMPOSE_PROJECT=mice bash ./install_detection_rc2.sh
```

Используйте исправленный скрипт из main: исходный RC2 Release сохраняется
без изменений, включая его исторический установщик и SHA256SUMS. Новый скрипт
по-прежнему проверяет все оригинальные артефакты RC2, включая исторический
скрипт, но не запускает его. Временные management-контейнеры используют
отдельный Compose override без healthcheck, а штатный neural worker
сохраняет обычный healthcheck. Перед первым запуском worker удаляется только
его устаревший файл метрик, когда сервис остановлен. Это устраняет конфликт
UID при установке от root или обычного пользователя; права каталога 1777 не
меняются. Уже работающему RC2 переустановка не нужна. Никаких ручных web-действий, обучения, подбора
порогов или повторной оценки корпусов не требуется.

Сценарий: блокировка повторного запуска → загрузка Release → SHA256SUMS →
сверка тега и exact SHA → backup существующей БД `pg_dump -Fc` до миграций →
build → остановка писателей → migrate → export конфигурации → неактивное
создание недостающих категорий → идемпотентный CPU-импорт пяти моделей →
атомарное применение RU4/политик/настроек → initialize administrator без
смены существующего пароля → проверка конфигурации → запуск сервисов и
healthcheck → два синтетических EML через штатную очередь до инцидента.
При ошибке сценарий прекращается и не объявляет успех. Ошибка build/import
может оставить созданные неактивные категории/импортированные неактивные
модели; полное применение конфигурации всегда атомарно. После ошибки
устраните причину и повторите ту же команду; не удаляйте volumes.

Резервные копии: `$MICE_RC2_DIRECTORY/backups/<UTC-time>-<pid>/` (0700).
Секретный `.env` не копируется в Release. При восстановлении остановите
писателей, используйте штатный `pg_restore` из `database.dump` в исходную
БД, восстановите исходную ревизию/Compose. Перед восстановлением убедитесь,
что это правильная БД; автоматическое разрушительное восстановление не
выполняется. Обновление не удаляет volumes, сообщения или инциденты.

После успеха используйте созданный `$MICE_RC2_DIRECTORY/start.sh` для
перезапуска: он сохраняет exact Compose overlay, профиль и runtime-флаги,
но не содержит паролей. Запуск произвольным старым Compose без этих флагов
не является установленной RC2-конфигурацией.

## Активная конфигурация

* Все 12 канонических категорий RU4 активны. Десять остальных категорий
  используют предоставленные RU4 правила, их enabled/risk/priority и условия,
  без изменения весов или новой калибровки.
* Финансовые планы `pack-ru2-financial-plans`: только managed SetFit model-2,
  абзацы, без темы, max, native limit 2048, overlap 0.5,
  **threshold `0.9941135048866272`**. Источник: frozen v3
  `models.model-2.selected.single`, `paragraph.body.windows.max`.
* Коммерческие условия `pack-ru2-pricing`: только managed RuBERT model-5,
  **threshold `0.002263581147417426`**, `top2_mean`, с темой, 128 токенов
  **тела**, stride 64. Версионированная семантика
  `body-windows-b1000-v1`, не общий бюджет 128 из v3. Сначала выбираются
  исходные character spans по offsets токенизатора тела, затем
  `subject.strip() + '\n' + fragment` ретокенизируется. Предел модели 512;
  слишком длинный фрагмент делится с safe budget
  `512 - subject_tokens - special_tokens - 2`, stride `budget//2`.
  Источник: B500-locked
  `standalone_pricing.RuBERT.tokens128.subject+fragment.top2_mean@f1`
  в B1000 `locked-configurations.json`; совпадает с диагностической строкой
  90.91% precision / 100% recall / 95.24% F1 на partial-100. Это не
  независимое подтверждение качества или гарантия 95% на новых письмах.
* Обе выбранные категории: OR (`any`), риск ML-правила 70, по одному
  активному managed ML-правилу. RU4 словари, TF-IDF, прочие SetFit/RuBERT
  и гипотезы Horizon сохранены как выключенные альтернативы в этих двух
  категориях. AND/priority доступны, но не выбраны по умолчанию.
* Все пять моделей импортируются с точным SHA и исходным native format,
  остаются без глобальной публикации; explicit binding работает отдельно.
* Восемь managed политик активны, non-shadow, non-archived. «Коммерческая
  тайна»: категории CONFIDENTIAL, financial-plans, internal-docs, pricing;
  min_risk=60, min_count=1, category_match=any, без ограничения направления
  или отправителя. Поэтому ML-риск 70 достаточен для создания инцидента.
* `MICE_ML_INFERENCE_ENABLED=true`, native detectors.ml=true,
  профиль neural-inference, neural worker. Обучающие workers не запускаются.
  Horizon/LLM/semantic runtime gates выключены, глобальная публикация моделей
  не меняется. Нормализатор и остальные detector settings сохраняются.
  ML получает штатный document body и subject, внутри контекста только strip;
  нормализованная поисковая копия текста не подменяет ML-вход.

## Безопасное обновление RU3

Новая схема native settings v2 включает policies и managed provenance;
v1 остаётся поддерживаемой. Источник RU4 связан SHA256 с JSON в исходниках.
Маркер `dlp_ru4_managed` сохраняет digest, происхождение и фактические policy
IDs. `dlp_rulepack.name=RU4` блокирует старые RU3 bootstrap/upgrade/calibration
и импорт RU2 поверх managed-каталога.

Архивируются только deterministic original/calibrated RU3 UUID и правила
с надёжной per-rule ownership audit записью. Префикс категории или название
правила не являются признаком владения. Правила soft-delete + disable;
historical findings/snapshots/PolicyRevision и сообщения не переписываются.
Независимые правила сохраняются. Если в одной из двух выбранных категорий
есть включённые независимые правила, standalone-режим нельзя гарантировать:
импорт останавливается с перечнем ID, не выключая эти правила. Это конфликт
локальной конфигурации, а не повод тихо удалить пользовательские настройки.

Политики связываются стабильным managed UUID/сохранённым mapping. При
первом RU3 upgrade допускается принятие существующей политики по
однозначному имени **только** с RU3 marker + точным template condition subset
или надёжным ownership audit. Неоднозначное имя, локально изменённые
управляемые условия и архивированная политика — явный конфликт/отказ.
Заданные RU4 template поля имеют приоритет; дополнительные локальные поля
conditions сохраняются и проверяются native validator. Независимые политики
не включаются и не заменяются. Перед/после изменений сохраняются policy
revisions, полный pre-change config audit и deploy backups.

Повторное применение того же digest — no-op: нет дубликатов, повторного
inference или reactivation архивных правил. Повторный CLI-импорт по checksum
пропускает уже установленные совместимые модели. После ручного изменения
конфигурации установщик обнаружит drift проверкой и не объявит успех.
INN/PHONE aliases канонизируются в managed policy references; legacy alias
категории выключаются, исторические записи не удаляются.

## Артефакты и ограничения

`models.zip` совпадает с RC1 побайтно: 436520339 bytes,
SHA256 `56e1722b3f9f70e16c7d2e9fab10f5896904aa75e3c761038cd5c4bba25a95e7`.
Остальные файлы: `detection-settings.json`, `model-manifest.json` (включает
selected settings/provenance), `HANDOFF.md`, `SOURCE-REVISION.txt`, `SHA256SUMS`,
`install_detection_rc2.sh`. Секретов, исходных эталонных документов, корпусов,
базовых моделей, Trainer/venv и Horizon checkpoint в Release нет.

Horizon опционален и для этих defaults не нужен. Установщик не переустанавливает
существующую модель; изолированный пустой mount означает unavailable/disabled.
При отдельном осознанном включении используйте уже имеющуюся совместимую
`Horizon-Labs/multilingual-zeroshot-base`, revision
`a9a5a24e58c794a0f7532d3de842236435a9ae22`, и штатный local bind. Ничего
не скачивается автоматически в neural worker.

Локально: PostgreSQL/pgvector functional upgrade/rollback/history/idempotency,
native evidence→policy→incident и targeted unit-тесты; см. validation report.
Полный Docker build/start и реальные EML smoke исполняет автоматический
установщик на втором ПК: доступ к Docker daemon на первом ПК отсутствует.
При провале smoke установка **не** считается успешной. Это не исследование
корпуса и не подбор порогов: только два синтетических функциональных письма.