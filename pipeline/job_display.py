"""Presentation names for diagnostic jobs; persisted identifiers stay unchanged."""
STATUS_LABELS = {
    "PENDING": "Ожидает", "RUNNING": "В работе", "DONE": "Завершено",
    "DEAD": "Ошибка", "CANCELLED": "Отменено",
}
QUEUE_LABELS = {
    "neural": "Нейросетевые модели", "neural_training": "Обучение нейросетей",
    "semantic": "Семантический анализ", "ingestion": "Приём писем",
    "analysis": "Анализ писем", "extraction": "Извлечение текста",
    "ocr": "Распознавание текста", "ocr_deep": "Углублённое OCR", "detection": "Проверка правил",
    "ml": "Классические ML-модели", "llm": "LLM-анализ", "policy": "Политики",
    "notifications": "Уведомления", "training": "Обучение моделей",
    "maintenance": "Обслуживание системы",
}
KIND_LABELS = {
    "normalizer.preview": "Проверка нормализации текста",
    "analysis.analyze": "Единый анализ письма",
    "analysis.group_trial": "Пробная проверка группы правил",
    "analysis.grouped": "Проверка групп правил",
    "neural.grouped": "Нейросетевая проверка групп правил",
    "neural.infer": "Нейросетевая проверка",
    "ml.infer": "Проверка классическими моделями",
    "llm.grouped": "Арбитраж LLM",
    "llm.infer": "Проверка LLM",
    "horizon.infer": "Проверка Horizon",
    "llm.probe": "Проверка доступности LLM",
    "models.import": "Импорт обученных моделей",
    "models.onnx_export": "Экспорт и проверка ONNX",
    "models.horizon_onnx_validate": "Проверка ONNX Horizon",
    "maintenance.gc": "Удаление неиспользуемых данных",
    "maintenance.retention": "Очистка по срокам хранения",
    "maintenance.technical_retention": "Очистка технической истории",
    "maintenance.mail_threads": "Обновление цепочек писем",
    "maintenance.recover": "Восстановление доставки заданий",
    "maintenance.resources": "Сбор статистики ресурсов",
    "semantic.reindex": "Обновление семантического индекса",
    "semantic.detect": "Семантическая проверка",
    "semantic.search": "Семантический поиск",
    "visual.detect": "Визуальная проверка",
    "visual.reference": "Индексация визуального эталона",
    "visual.index": "Визуальная индексация архива",
    "visual.search": "Визуальный поиск / проверка эталона",
    "training.model": "Обучение классической модели",
    "training.neural": "Обучение нейросети",
    "ingestion.bundle": "Распаковка почтового архива",
    "ingestion.parse": "Разбор входящего письма",
    "detection.detect": "Проверка детекторов",
    "ocr.complete": "Завершение OCR",
    "ocr.deep": "Углублённое OCR",
    "extraction.extract": "Извлечение содержимого",
    "policy.evaluate": "Оценка политик",
    "policy.reevaluate_batch": "Переоценка политик",
    "notifications.deliver": "Отправка уведомления",
}


def stage_groups(rows):
    main, maintenance = [], []
    for row in rows:
        item = {**row, "kind_label": KIND_LABELS.get(row["kind"], row["kind"])}
        if "status" in row:
            item["status_label"] = STATUS_LABELS.get(row["status"], row["status"])
        (maintenance if row["kind"].startswith("maintenance.") else main).append(item)
    return main, maintenance


def choices(labels, selected=""):
    result = list(labels.items())
    if selected and selected not in labels:
        result.append((selected, selected))
    return result


def decorate_jobs(jobs):
    for job in jobs:
        job.kind_label = KIND_LABELS.get(job.kind, job.kind)
        job.queue_label = QUEUE_LABELS.get(job.queue, job.queue)
        job.status_label = STATUS_LABELS.get(job.status, job.status)
