# Самостоятельный MICE Trainer

Основная ветка Trainer — `trainer/main`; промышленную `main` не изменять.
CLI, профили RuBERT, подготовка датасетов и эксперименты описаны в
[руководстве Trainer](tools/mice-trainer/README.md). Поддержка SetFit и TF-IDF
и нативные форматы экспорта MICE сохранены.

Существующий `code-checks.yml` перенесён из `main` и адаптирован для push и PR
в `trainer/main`: синтаксис, CLI, синтетические датасеты, метрики, балансировка,
групповые выборки и форматы экспорта. Только лёгкие Python-зависимости;
без Docker, PyTorch, CUDA, Transformers, скачивания моделей и реального обучения.
GPU-проверки обучения и загрузку реальных экспортов выполнять отдельно на GPU-ПК
по прямому заданию. Успешные Actions локально не дублировать.

На обоих компьютерах работать в отдельном checkout Trainer: `git switch trainer/main`,
затем `git pull --ff-only origin trainer/main`. Перед переключением сохранить свою работу.
Окружение и базовые модели использовать локально; письма, датасеты, веса, секреты
и результаты хранить вне Git, например в `~/mice-trainer-data`.
Команды развёртывания MICE ниже — историческая документация промышленной системы,
не инструкции для Trainer: не запускать их в checkout Trainer.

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
