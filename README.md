# Native detection integration handoff

For the five-model runtime release candidate and second-PC build/import/acceptance
instructions, see [docs/DETECTION-HANDOFF.md](docs/DETECTION-HANDOFF.md).
Local validation and limitations: [docs/DETECTION-INTEGRATION-VALIDATION.md](docs/DETECTION-INTEGRATION-VALIDATION.md).
Research settings are not enabled automatically; Trainer is not a runtime dependency.

# MICE

Пассивный анализ копий почты: Django + HTMX, Celery, RabbitMQ,
PostgreSQL/pgvector, Nginx, изолированные Parser, OCR и LibreOffice Converter.
React, FastAPI, SQLAlchemy и Alembic не используются.

## Локальный запуск

```sh
cp .env.example .env
# Заменить секреты; ADMIN_PASSWORD — минимум 16 случайных символов.
docker compose up -d --build
docker compose exec -T web python manage.py initialize_mice
```

Интерфейс: http://localhost:8080. Пользователь admin, пароль из .env.
Инициализация не меняет существующий пароль. Системные категории создаются миграциями.
HTTP и MICE_COOKIE_SECURE=false допустимы только локально. Для удалённого
доступа необходимы TLS и MICE_COOKIE_SECURE=true.

Основной pipeline и LLM worker запускаются по умолчанию. ML inference и
передача писем внешней LLM выключены по умолчанию; LLM worker ожидает настройки
администратора. SMTP, импорт каталога, обучение и semantic включаются только явными profiles.
Настройка SMTP BCC: [Приём почты](docs/SMTP-INTAKE.md).
Внешний LLM: [подключение и управление](docs/LLM-CONTROL.md).
Модели data/models и тестовые наборы необходимо сохранять отдельно от БД.
Не применять глобальный Docker prune.

## Проверки

```sh
docker compose exec -T web python manage.py check
docker compose exec -T web python manage.py test identity records pipeline policy_engine --noinput
docker compose ps
```

EML/MSG загружаются на странице «Импорт почты». Прикладные данные хранятся
в PostgreSQL. Не подключать реальные враждебные файлы без отдельной
оценки безопасности и нагрузочного тестирования.
