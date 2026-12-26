"""Structured controls for the unchanged category-rule configuration contract."""
from django import forms

from policy_engine.rule_config import INDEPENDENT_KINDS, validate_config
from policy_engine.ml_compatibility import incompatibility
from records.models import CategoryRule, MLModel, Reference


from app.rule_scope import DIRECTION_CHOICES, NEURAL_KINDS


class StructuredRuleForm(forms.ModelForm):
    direction_mode = forms.ChoiceField(required=False, choices=[("inherit", "Наследовать категорию"), ("custom", "Индивидуально")], label="Направление проверки")
    mail_directions = forms.MultipleChoiceField(required=False, choices=DIRECTION_CHOICES, widget=forms.CheckboxSelectMultiple, label="Индивидуальные направления")
    max_attachment_chars = forms.IntegerField(required=False, min_value=0, max_value=100_000_000,
        label="Максимум символов текста вложения", help_text="0 — без ограничения. Лимит относится только к этому нейросетевому правилу.")

    detector = forms.ChoiceField(required=False, label='Встроенный детектор')
    reset_native = forms.BooleanField(required=False, label='Восстановить параметры детектора по умолчанию')
    native_risk = forms.BooleanField(required=False, label='Использовать штатный риск детектора')
    inn_lengths = forms.TypedMultipleChoiceField(required=False, coerce=int, initial=[10, 12], choices=[(10, '10 цифр'), (12, '12 цифр')], label='Форматы ИНН')
    checksum = forms.BooleanField(required=False, initial=True, label='Проверять контрольную сумму ИНН', help_text='Предупреждение: отключение допускает некорректные ИНН и повышает число ложных срабатываний.')
    confirmed_only = forms.BooleanField(required=False, label='Только СНИЛС с верной контрольной суммой')
    phone_prefixes = forms.MultipleChoiceField(required=False, initial=['+7', '8'], choices=[('+7', '+7'), ('8', '8')], label='Префиксы телефона')
    email_scope = forms.ChoiceField(required=False, initial='all', choices=[('all', 'Все адреса'), ('internal', 'Корпоративные адреса'), ('external', 'Внешние адреса')], label='Область email', help_text='Используется существующий список корпоративных доменов SMTP.')
    email_domains = forms.CharField(required=False, label='Разрешённые домены — по одному на строку', widget=forms.Textarea(attrs={'rows': 2}))
    exclude_domains = forms.CharField(required=False, label='Исключённые домены — по одному на строку', widget=forms.Textarea(attrs={'rows': 2}))
    formats = forms.MultipleChoiceField(required=False, initial=['compact', 'separated'], choices=[('compact', 'Без разделителей'), ('separated', 'С разделителями')], label='Разделители реквизитов')
    required_context = forms.CharField(required=False, label='Требуемый контекст — по одной фразе на строку', widget=forms.Textarea(attrs={'rows': 2}))
    context_window = forms.IntegerField(required=False, initial=160, min_value=20, max_value=2000, label='Окно контекста детектора, символов')
    evidence_role = forms.ChoiceField(required=False, initial='detection', label='Роль правила', choices=[('detection', 'Самостоятельное обнаружение в группе'), ('context', 'Дополнительный контекст'), ('confirmation', 'Подтверждение'), ('required', 'Обязательное условие')])
    context_scope = forms.ChoiceField(required=False, initial='attachment', label='Область сопоставления контекста', choices=[('fragment', 'Фрагмент'), ('window', 'Окно вокруг совпадения'), ('page', 'Страница'), ('attachment', 'Вложение / тело'), ('message', 'Письмо')])
    context_distance = forms.IntegerField(required=False, initial=500, min_value=20, max_value=10000, label='Размер окна сопоставления, символов')
    visual_reference_ids = forms.MultipleChoiceField(required=False, label='Визуальные эталоны', widget=forms.CheckboxSelectMultiple)
    visual_similarity = forms.FloatField(required=False, initial=.85, min_value=.5, max_value=1, label='Порог визуального сходства')
    from app.russian_docs import DOC_TYPE_CHOICES
    method = forms.ChoiceField(required=False, initial='combined', label='Метод визуального обнаружения', choices=[('combined', 'DINOv2 + OpenCV'), ('vector', 'DINOv2 — только векторы'), ('russian_docs', 'RussianDocsOCR (тип документа)')])
    russian_doc_types = forms.MultipleChoiceField(required=False, choices=DOC_TYPE_CHOICES, widget=forms.CheckboxSelectMultiple, label='Типы документов RussianDocsOCR')
    russian_docs_threshold = forms.FloatField(required=False, initial=.2, min_value=0, max_value=1, label='Минимальная оценка RussianDocsOCR', help_text='Экспериментальный порог расстояния до центра класса, не вероятность. Эталон не нужен.')
    min_inliers = forms.IntegerField(required=False, initial=8, min_value=8, max_value=100, label='Минимум согласованных точек OpenCV')
    min_inlier_ratio = forms.FloatField(required=False, initial=.35, min_value=.1, max_value=1, label='Минимальная доля согласованных точек')
    risk = forms.IntegerField(required=False, min_value=0, max_value=100, initial=70)
    independent_detection = forms.BooleanField(required=False, label='Самостоятельное обнаружение')

    def _get_validation_exclusions(self):
        # IntegerField and clean() validate this scalar locally; avoid a SQL
        # SELECT solely to revalidate its identical database CHECK constraint.
        return super()._get_validation_exclusions() | {'risk'}
    phrases = forms.CharField(required=False, label="Ключевые фразы — по одной на строку", widget=forms.Textarea(attrs={"rows": 4}))
    exclude_phrases = forms.CharField(required=False, label="Исключающие фразы — по одной на строку", widget=forms.Textarea(attrs={"rows": 3}))
    ml_exclusion_mode = forms.ChoiceField(required=False, label="Способ применения исключений ML", choices=[
        ("off", "Не применять"),
        ("input", "Исключать фразы из входа модели"),
        ("evidence", "Исключать только локализованные доказательства (2HEAD)"),
    ], help_text="Вход: целые фразы без учёта регистра заменяются пробелами. Доказательства: классификация сохраняется.")
    match_type = forms.ChoiceField(required=False, initial="substring", label="Сопоставление", choices=[
        ("substring", "Подстрока"), ("word", "Целое слово"), ("morphology", "Морфология"), ("flexible", "Гибкое совпадение")])
    min_score = forms.IntegerField(required=False, initial=1, min_value=1, max_value=1000, label="Минимальная сумма весов")
    window = forms.IntegerField(required=False, initial=12, min_value=1, max_value=80, label="Окно слов")
    ordered = forms.BooleanField(required=False, label="Учитывать порядок терминов")
    pattern = forms.CharField(required=False, label="Безопасный Regex", max_length=120)
    reference_ids = forms.MultipleChoiceField(required=False, label="Эталонные документы (текстовые и визуальные)", widget=forms.CheckboxSelectMultiple)
    min_similarity = forms.FloatField(required=False, initial=.8, min_value=.5, max_value=1, label="Минимальное сходство")
    min_confidence = forms.FloatField(required=False, min_value=0, max_value=1, label="Индивидуальный порог правила")
    model_sha256 = forms.ChoiceField(required=False, label='Модель')
    model_thresholds = forms.BooleanField(required=False, initial=True,
        label='Наследовать порог обученной модели',
        help_text='Выключите только для явного переопределения. Используется один порог: модели либо правила.')
    dual_threshold = forms.BooleanField(required=False, label='Двухпороговое обнаружение (2HEAD)',
        help_text='Нижний порог модели, верхний порог правила; до трёх дополнительных проверок контекста.')
    configure_context = forms.BooleanField(required=False,
        label='Настроить разбиение текста (иначе — один вход с обрезкой до лимита модели)',
        widget=forms.CheckboxInput(attrs={'title':
            'Без галочки текст передаётся модели одним входом; часть сверх лимита модели отбрасывается. '
            'С галочкой используются выбранные параметры разбиения, перекрытия, учёта темы и объединения оценок. '
            'После изменения разбиения проверьте порог уверенности на контрольных примерах.'}))
    text_mode = forms.ChoiceField(required=False, label='Анализ текста', choices=[('whole', 'Целый текст'), ('paragraph', 'По абзацам'), ('windows', 'Скользящие окна')])
    context_size = forms.TypedChoiceField(required=False, coerce=int, initial=512, label='Контекст, включая тему и спецтокены', choices=[(n, n) for n in (128, 256, 512, 768, 1024, 1536, 2048)])
    overlap = forms.FloatField(required=False, initial=.5, min_value=0, max_value=.99, label='Перекрытие окон (доля 0–0.99)')
    include_subject = forms.BooleanField(required=False, label='Учитывать тему письма')
    ml_aggregation = forms.ChoiceField(required=False, initial='max', label='Агрегация ML', choices=[('max', 'max'), ('top2_mean', 'top2_mean')])
    semantics = forms.ChoiceField(required=False, initial='context-v3', label='Семантика токенов', choices=[
        ('context-v3', 'Общий бюджет v3'), ('body-windows-b1000-v1', 'B1000: 128 токенов тела, затем тема; предел 512')])
    llm_criterion = forms.CharField(required=False, max_length=2000, label='Критерий обнаружения LLM', widget=forms.Textarea(attrs={'rows': 4}))
    llm_threshold = forms.FloatField(required=False, initial=.75, min_value=.01, max_value=1, label='Минимальная уверенность LLM')
    positive_hypotheses = forms.CharField(required=False, label='Horizon: положительные гипотезы (по одной на строку)', widget=forms.Textarea(attrs={'rows': 4}))
    excluding_hypotheses = forms.CharField(required=False, label='Horizon: исключающие гипотезы (по одной на строку)', widget=forms.Textarea(attrs={'rows': 3}))
    horizon_threshold = forms.FloatField(required=False, initial=.5, min_value=.01, max_value=1, label='Порог Horizon')
    combine = forms.ChoiceField(required=False, initial='mean', label='Объединение гипотез', choices=[(x,x) for x in ('single','mean','max','min','subtract','product')])
    aggregation = forms.ChoiceField(required=False, initial='max', label='Агрегация фрагментов', choices=[(x,x) for x in ('max','mean','top2_mean','noisy_or')])

    class Meta:
        model = CategoryRule
        fields = ["title", "kind", "risk", "inherit_risk", "priority", "enabled"]
        widgets = {"kind": forms.Select(choices=[("keywords", "Ключевые слова"), ("regex", "Безопасный Regex"),
                                                  ("reference", "Эталонные документы"), ("ml", "ML-модель"), ('horizon', 'Horizon Zero-shot'), ('llm', 'Внешняя LLM')])}

    def __init__(self, *args, category_id=None, **kwargs):
        super().__init__(*args, **kwargs)
        from app.native_rules import DETECTOR_CODES, validate
        self.fields['detector'].choices = [(code, code) for code in sorted(DETECTOR_CODES)]
        self.fields['kind'].widget.choices = list(self.fields['kind'].widget.choices) + [('native', 'Встроенный детектор'), ('visual', 'Визуальный детектор'), ('semantic', 'Семантический поиск')]
        # Formsets construct new/empty rules without a category FK. The view
        # supplies the trusted category ID, never a hidden or posted value.
        self.category_id = category_id or self.instance.category_id
        self.fields['inherit_risk'].label = 'Использовать базовый риск категории'
        self.fields['inherit_risk'].widget.attrs['data-inherit-risk'] = ''
        if self.is_bound and self.data.get(self.add_prefix('risk')) in (None, ''):
            self.initial['risk'] = self.instance.risk
        self.fields["reference_ids"].choices = list(Reference.objects.order_by('name').values_list('pk', 'name'))
        config = self.instance.config or {}
        self.initial.update(direction_mode="custom" if config.get("mail_directions") else "inherit",
                            mail_directions=config.get("mail_directions", [key for key, _ in DIRECTION_CHOICES]),
                            max_attachment_chars=config.get("max_attachment_chars", 0))
        if self.instance.kind == 'reference' and config.get('native_risk'):
            self.fields['min_similarity'].min_value = 0
            self.fields['min_similarity'].validators = [
                validator for validator in self.fields['min_similarity'].validators
                if getattr(validator, 'code', '') != 'min_value']
            self.fields['min_similarity'].widget.attrs['min'] = 0
        self.fields['visual_reference_ids'].choices = [(r.pk, r.name) for r in Reference.objects.order_by('name') if r.fingerprint.get('visual_template')]
        if not self.fields['visual_reference_ids'].choices:
            self.fields['visual_reference_ids'].help_text = 'Визуальных эталонов пока нет. Сначала добавьте их в разделе «Эталонные документы» → «Визуальные эталоны». RussianDocsOCR работает без эталона.'
        if self.instance.kind == 'native':
            self.initial.update(validate({'detector': config['detector']}))
        for key in ('detector', 'native_risk', 'inn_lengths', 'checksum', 'confirmed_only', 'phone_prefixes', 'email_scope', 'formats', 'context_window', 'evidence_role', 'context_scope', 'context_distance', 'method', 'min_inliers', 'min_inlier_ratio'):
            if key in config:
                self.initial[key] = config[key]
        for key in ('email_domains', 'exclude_domains', 'required_context'):
            self.initial[key] = '\n'.join(config.get(key, []))
        self.initial['visual_reference_ids'] = config.get('reference_ids', []) if self.instance.kind == 'visual' else []
        russian = self.instance.kind == 'visual' and config.get('method') == 'russian_docs'
        self.initial['visual_similarity'] = .85 if russian else config.get('min_similarity', .85)
        self.initial['russian_doc_types'] = config.get('doc_types', []) if russian else []
        self.initial['russian_docs_threshold'] = config.get('min_similarity', .2) if russian else .2
        self.initial['independent_detection'] = config.get('independent_detection') is True
        self._models = {}
        self._compatible_models = {}
        self.saved_model_sha = config.get('model_sha256', '') if self.instance.kind == 'ml' else ''
        self.model_binding_warning = ''
        choices = [('', 'Выберите модель')]
        thresholds = {}
        # Read metadata only; inactive/experimental but compatible models remain
        # selectable explicitly, just as before. Smoke models never qualify.
        model_rows = MLModel.objects.defer('artifact').order_by('name', 'pk')
        for model in model_rows:
            sha = model.artifact_sha256
            if not sha:
                continue
            self._models[sha] = model
        for sha, model in self._models.items():
            reason = incompatibility(model, self.category_id)
            if not reason:
                self._compatible_models[sha] = model
                choices.append((sha, f'Конкретная обученная модель: {model.name} / {model.engine} / {sha[:12]}'))
                thresholds[sha] = self.model_threshold(model)
        if self.saved_model_sha and self.saved_model_sha not in self._compatible_models:
            model = self._models.get(self.saved_model_sha)
            self.model_binding_warning = incompatibility(model, self.category_id)
            name = model.name if model else 'Модель отсутствует'
            choices.append((self.saved_model_sha, f'Несовместимая сохранённая модель: {name} / {self.saved_model_sha[:12]}'))
            if model:
                thresholds[self.saved_model_sha] = self.model_threshold(model)
        self.fields['model_sha256'].choices = choices
        self.no_compatible_models = not self._compatible_models
        import json
        self.fields['model_sha256'].widget.attrs['data-model-thresholds'] = json.dumps(thresholds)
        self.initial['model_sha256'] = config.get('model_sha256', '')
        from app.ml_thresholds import uses_model_threshold
        self.initial['model_thresholds'] = uses_model_threshold(config)
        if self.instance.pk and not config.get('model_thresholds'):
            self.initial['min_confidence'] = config.get('min_confidence', .7)
        self.initial['dual_threshold'] = config.get('dual_threshold', False)
        self.initial['ml_exclusion_mode'] = config.get('ml_exclusion_mode', 'off')
        self.fields['model_sha256'].widget.attrs['data-model-engines'] = json.dumps(
            {sha: model.engine for sha, model in self._models.items()})
        self.initial['configure_context'] = 'context' in config
        self.ml_threshold_summary = []
        self.legacy_models = [self._models[sha].name if sha in self._models else sha[:12]
                              for sha in config.get("legacy_model_sha256s", ())]
        selected_sha = self.data.get(self.add_prefix('model_sha256'), '') if self.is_bound else config.get('model_sha256', '')
        inherit = bool(self.data.get(self.add_prefix('model_thresholds'))) if self.is_bound else uses_model_threshold(config)
        for sha, model in self._compatible_models.items():
            if sha != selected_sha:
                continue
            self.ml_threshold_summary.append({'name': model.name, 'threshold': self.model_threshold(model) if inherit else (
                self.data.get(self.add_prefix('min_confidence')) if self.is_bound else config.get('min_confidence', .7)),
                'source': 'Модель' if inherit else 'Индивидуальное правило'})
        self.initial.update(config.get('context', {}))
        self.initial['ml_aggregation'] = config.get('context', {}).get('aggregation', 'max')
        for key in ("phrases", "exclude_phrases", 'positive_hypotheses', 'excluding_hypotheses'):
            self.initial[key] = "\n".join(config.get(key, []))
        self.initial['llm_criterion'] = config.get('criterion', '')
        # min_confidence is shared by ML and LLM configs, but their controls
        # have different ranges. Never seed the hidden LLM input from ML.
        self.initial['llm_threshold'] = config.get('min_confidence', .75) if self.instance.kind == 'llm' else .75
        self.initial['horizon_threshold'] = config.get('threshold', .5)
        for key in ("match_type", "min_score", "window", "ordered", "pattern", "reference_ids", "min_similarity", "min_confidence", 'combine', 'aggregation'):
            if key in config:
                self.initial[key] = config[key]
        if russian:
            self.initial['min_similarity'] = .8  # unrelated text-reference field
        terms = config.get("terms", [])
        for index in range(30):
            term = terms[index] if index < len(terms) else {}
            self.fields[f"term_{index}_text"] = forms.CharField(required=False, max_length=120, initial=term.get("text", ""), label="Термин")
            self.fields[f"term_{index}_weight"] = forms.IntegerField(required=False, min_value=1, max_value=100, initial=term.get("weight", 1), label="Вес")
            self.fields[f"term_{index}_required"] = forms.BooleanField(required=False, initial=term.get("required", False), label="Обязательный")
        self.term_rows = [(self[f"term_{i}_text"], self[f"term_{i}_weight"], self[f"term_{i}_required"]) for i in range(30)]

    def model_threshold(self, model):
        if model.engine == 'tfidf':
            labels, thresholds = model.metrics.get('labels'), model.metrics.get('thresholds')
            if not isinstance(labels, list) or not isinstance(thresholds, list):
                return None
            return next((threshold for label, threshold in zip(labels, thresholds)
                         if label == self.category_id), None)
        return model.metrics.get('threshold')

    def clean(self):
        values = super().clean()
        if values.get('risk') is None:
            values['risk'] = self.instance.risk
        if self.instance.config.get('builtin_context') and not self.data.get(self.add_prefix('evidence_role')):
            values['evidence_role'] = 'context'
        if self.errors:
            return values
        kind = values.get("kind")
        if kind in {"reference", "semantic"} and not values.get("reference_ids"):
            self.add_error("reference_ids", "Выберите хотя бы один эталонный документ.")
            return values
        if kind == "visual":
            if values.get("method") == "russian_docs":
                if not values.get("russian_doc_types"):
                    self.add_error("russian_doc_types", "Выберите хотя бы один тип документа.")
                    return values
            elif not values.get("visual_reference_ids"):
                self.add_error("visual_reference_ids", "Выберите хотя бы один визуальный эталон.")
                return values
        config = {"exclude_phrases": [line.strip() for line in values.get("exclude_phrases", "").splitlines() if line.strip()]}
        if kind == 'native':
            from app.native_rules import validate
            code = values.get('detector')
            from app.native_rules import TEXT_CODES
            config.update(detector=code, native_risk=values.get('native_risk', False))
            if code in TEXT_CODES:
                config.update(required_context=[p.strip() for p in values.get('required_context', '').splitlines() if p.strip()],
                              context_window=values.get('context_window') or 160)
            if code in {'INN', 'PHONE', 'RU_SNILS', 'RU_PASSPORT'}:
                config['formats'] = values.get('formats') or ['compact', 'separated']
            if code == 'INN':
                config.update(inn_lengths=values.get('inn_lengths') or [10, 12], checksum=values.get('checksum', True))
            elif code == 'RU_SNILS':
                config['confirmed_only'] = values.get('confirmed_only', False)
            elif code == 'PHONE':
                config['phone_prefixes'] = values.get('phone_prefixes') or ['+7', '8']
            elif code == 'EMAIL':
                config['email_scope'] = values.get('email_scope') or 'all'
                for key in ('email_domains', 'exclude_domains'):
                    config[key] = [p.strip() for p in values.get(key, '').splitlines() if p.strip()]
            if values.get('reset_native'):
                try:
                    config = validate({'detector': code, 'native_risk': values.get('native_risk', False)})
                except ValueError as exc:
                    raise forms.ValidationError(str(exc)) from exc
        elif kind == 'visual':
            method = values.get('method') or 'combined'
            if method == 'russian_docs':
                config.update(method=method, doc_types=values.get('russian_doc_types', []),
                              min_similarity=values['russian_docs_threshold'] if values.get('russian_docs_threshold') is not None else .2)
            else:
                config.update(reference_ids=values.get('visual_reference_ids', []),
                    min_similarity=values.get('visual_similarity') if values.get('visual_similarity') is not None else .85,
                    method=method, min_inliers=values.get('min_inliers') or 8,
                    min_inlier_ratio=values.get('min_inlier_ratio') if values.get('min_inlier_ratio') is not None else .35)
        elif kind == "keywords":
            config.update({"phrases": [line.strip() for line in values.get("phrases", "").splitlines() if line.strip()],
                           "match_type": values.get("match_type") or "substring", "min_score": values.get("min_score") or 1,
                           "window": values.get("window") or 12, "ordered": values.get("ordered", False),
                           "terms": [{"text": values[f"term_{i}_text"], "weight": values.get(f"term_{i}_weight") or 1,
                                      "required": values.get(f"term_{i}_required", False)} for i in range(30) if values.get(f"term_{i}_text")]})
        elif kind == "regex":
            config["pattern"] = values.get("pattern", "")
        elif kind in {"reference", 'semantic'}:
            config.update(reference_ids=values.get("reference_ids", []), min_similarity=values.get("min_similarity") if values.get("min_similarity") is not None else .8)
            if kind == 'reference' and self.instance.config.get('native_risk'):
                config['native_risk'] = True
        elif kind == "ml":
            sha = values.get('model_sha256')
            if self.add_prefix("model_sha256") not in self.data and self.saved_model_sha:
                sha = values["model_sha256"] = self.saved_model_sha
            previous = self.instance.config or {}
            if not sha and values.get("enabled") and (
                    self.instance._state.adding or self.instance.kind != "ml" or self.saved_model_sha):
                self.add_error("model_sha256", "Назначьте модель включённому ML-правилу.")
                return values
            if previous.get("legacy_standalone") and not sha:
                self.add_error("model_sha256", "Назначьте модель существующей проверке.")
                return values
            mode = values.get('ml_exclusion_mode') or 'off'
            if mode == 'evidence' and (not sha or getattr(self._models.get(sha), 'engine', '') != 'rubert-multitask'):
                raise forms.ValidationError('Исключение доказательств требует конкретной модели 2HEAD.')
            if mode != 'off':
                config['ml_exclusion_mode'] = mode
            if sha:
                problem = incompatibility(self._models.get(sha), self.category_id)
                if problem:
                    # An existing bad binding must be visible and removable.
                    # Disabling it is safe even if its model was deleted;
                    # retain its exact historical configuration until rebound.
                    if sha == self.saved_model_sha and not values.get('enabled'):
                        if not 0 <= values.get("risk", -1) <= 100 or not 0 <= values.get("priority", -1) <= 10000:
                            raise forms.ValidationError("Риск: 0–100; приоритет: 0–10000")
                        return values
                    self.add_error('model_sha256', problem + ' Выберите совместимую модель или отключите существующее правило.')
                    return values
            if values.get('model_thresholds'):
                config['model_thresholds'] = True
            else:
                threshold = values.get('min_confidence')
                if threshold is None:
                    raise forms.ValidationError('Включите наследование порога модели или явно укажите индивидуальный порог.')
                config['min_confidence'] = threshold
            if sha:
                config['model_sha256'] = sha
            if values.get('dual_threshold'):
                if not sha or self._models[sha].engine != 'rubert-multitask':
                    raise forms.ValidationError('Двухпороговый режим доступен только для конкретной модели 2HEAD')
                lower = self.model_threshold(self._models[sha])
                if values.get('model_thresholds') or type(lower) not in (int, float) or not 0 <= lower < config.get('min_confidence', 0) <= 1:
                    raise forms.ValidationError('Верхний порог должен быть больше порога модели; отключите наследование')
                config['dual_threshold'] = True
            if values.get('configure_context'):
                if sha and self._models[sha].engine == 'rubert-multitask':
                    raise forms.ValidationError('Multi-task использует окна из метаданных модели; дополнительная фрагментация запрещена')
                if not sha or self._models[sha].engine == 'tfidf':
                    raise forms.ValidationError('Выберите SetFit или RuBERT для фрагментации')
                config['context'] = dict(text_mode=values.get('text_mode') or 'whole',
                    context_size=values.get('context_size') or 512,
                    overlap=values['overlap'] if values.get('overlap') is not None else .5,
                    include_subject=values.get('include_subject', False), aggregation=values.get('ml_aggregation') or 'max',
                    semantics=values.get('semantics') or 'context-v3')
        elif kind == 'llm':
            config = {'criterion': values.get('llm_criterion', ''),
                      'min_confidence': values['llm_threshold'] if values.get('llm_threshold') is not None else .75}
        elif kind == 'horizon':
            config = {key: [s.strip() for s in values.get(key, '').splitlines() if s.strip()] for key in ('positive_hypotheses', 'excluding_hypotheses')}
            config.update(threshold=values.get('horizon_threshold') if values.get('horizon_threshold') is not None else .5,
                          combine=values.get('combine') or 'mean', aggregation=values.get('aggregation') or 'max')
        try:
            for key, default in [('evidence_role', 'detection'), ('context_scope', 'attachment'), ('context_distance', 500)]:
                value = values.get(key) or default
                if key in (self.instance.config or {}) or value != default:
                    config[key] = value
            if values.get('independent_detection') and kind in INDEPENDENT_KINDS:
                config['independent_detection'] = True
            original_scope = self.instance.config or {}
            if values.get("direction_mode") == "custom":
                config["mail_directions"] = values.get("mail_directions") or []
            elif not values.get("direction_mode") and original_scope.get("mail_directions"):
                config["mail_directions"] = original_scope["mail_directions"]
            if kind in NEURAL_KINDS:
                limit = values.get("max_attachment_chars")
                config["max_attachment_chars"] = original_scope.get("max_attachment_chars", 0) if limit is None else limit
            validated = validate_config(kind, config)
            original = self.instance.config or {}
            if not self.instance._state.adding and self.instance.kind == kind:
                previous = validate_config(kind, original)
                # Editing one weight must not sort phrases or materialize absent
                # defaults in an imported original configuration.
                updated = {
                    **original,
                    **{key: value for key, value in validated.items() if value != previous.get(key)},
                }
                if kind == 'ml':
                    if values.get("model_sha256"):
                        updated.pop("legacy_model_sha256s", None)
                    if original.get("model_sha256") != validated.get("model_sha256") or validated.get("context"):
                        updated.pop("legacy_ml_inference", None)
                    if validated.get('model_thresholds'):
                        updated['model_thresholds'] = True
                    # Explicitly clearing a selected model/context must not leave
                    # obsolete keys behind through the legacy preservation merge.
                    for key in ('model_sha256', 'context', 'min_confidence', 'model_thresholds', 'allow_experimental', 'dual_threshold', 'ml_exclusion_mode'):
                        if key not in validated:
                            updated.pop(key, None)
                if kind == 'visual' and (validated.get('method') == 'russian_docs' or previous.get('method') == 'russian_docs'):
                    updated = validated
                if kind == 'native':
                    # Switching detector or resetting must remove obsolete options.
                    updated = validated
                self.instance.config = updated
            else:
                self.instance.config = validated
            for key in ("mail_directions", "max_attachment_chars"):
                if key not in validated:
                    self.instance.config.pop(key, None)
                else:
                    self.instance.config[key] = validated[key]
            if not validated.get('independent_detection'):
                self.instance.config.pop('independent_detection', None)
        except (ValueError, TypeError, KeyError) as exc:
            raise forms.ValidationError(str(exc)) from exc
        if not 0 <= values.get("risk", -1) <= 100 or not 0 <= values.get("priority", -1) <= 10000:
            raise forms.ValidationError("Риск: 0–100; приоритет: 0–10000")
        return values

class BuiltinContextRuleForm(StructuredRuleForm):
    """Only annotations on existing native evidence; no new evidence or risk."""
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["kind"].widget.choices = [
            ("keywords", "Ключевые слова"), ("regex", "Безопасный Regex"),
        ]
        self.fields["risk"].widget = forms.HiddenInput()
        self.fields["risk"].initial = 0
        self.fields['inherit_risk'].widget = forms.HiddenInput()
        self.fields['independent_detection'].disabled = True
        self.fields['independent_detection'].widget = forms.HiddenInput()
        self.initial['independent_detection'] = False

    def clean(self):
        from app.category_catalog import CONTEXT_KINDS, CONTEXT_MARKER
        values = super().clean()
        if self.errors:
            return values
        if values.get("kind") not in CONTEXT_KINDS:
            self.add_error("kind", "Для встроенных категорий доступны только текстовые правила контекста.")
            return values
        values["risk"] = 0
        values['inherit_risk'] = False
        self.instance.config = {**self.instance.config, CONTEXT_MARKER: True}
        return values


class StandaloneMLRuleForm(forms.ModelForm):
    model_sha256 = forms.ChoiceField(label="Модель")

    class Meta:
        model = CategoryRule
        fields = ["title", "enabled"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        model_sha = self.instance.config["model_sha256"]
        self.initial["model_sha256"] = model_sha
        self.fields["model_sha256"].choices = [
            (model.artifact_sha256, model.name)
            for model in MLModel.objects.defer("artifact").order_by("name", "pk")
            if model.artifact_sha256 == model_sha or not incompatibility(model, self.instance.category_id)
        ]

    def save(self, commit=True):
        self.instance.config = {**self.instance.config, "model_sha256": self.cleaned_data["model_sha256"]}
        return super().save(commit=commit)
