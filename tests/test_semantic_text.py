import pytest

from app.semantic_text import VERSION, dataset_version, prepare, prepare_row


def test_content_and_original_are_preserved():
    original = 'Сумма 12 345,67 ₽; 12.12.2026 ☎ +7 (904) 380-68-41 😀\n> Цитата\n> Цитата'
    result = prepare(original)
    assert str(result) == original
    assert result.source == original
    assert prepare(result) is result
    assert prepare(result[:15]) is not None
    assert result.original_span(0, 5) == {'start': 0, 'end': 5, 'text': 'Сумма'}


def test_html_urls_entities_and_coordinates():
    raw = '<style>.x{color:red}</style><p>Привет 😀 &amp; мир</p><script>evil()</script><a href="https://bad.test/?token=123">Сумма 500 ₽</a> https://test.org/tracking.'
    result = prepare(raw)
    assert 'evil' not in result and 'color' not in result and 'https' not in result
    assert 'Привет 😀 & мир' in result and 'Сумма 500 ₽' in result
    start = result.index('Сумма')
    mapped = result.original_span(start, start + len('Сумма 500 ₽'))
    assert raw[mapped['start']:mapped['end']] == 'Сумма 500 ₽'
    assert result.original_span(result.index('&'), result.index('&') + 1) is None
    assert result.stats['removed_urls'] == 1
    assert str(result).endswith('.')


def test_literal_encoded_markup_is_not_interpreted_twice():
    result = prepare('Угроза &lt;script&gt;содержимое&lt;/script&gt;')
    assert '<script>содержимое</script>' in result
    assert prepare(result) is result


def test_only_explicit_representations_are_deduplicated():
    raw = 'Цитата\nЦитата\nЦитата\nЦитата'
    assert prepare(raw) == raw
    result = prepare(raw, representations=[{'start': 0, 'end': 13}, {'start': 14, 'end': len(raw)}])
    assert result == 'Цитата\nЦитата'
    assert result.stats['excluded_duplicates'] == 1


def test_removed_gap_never_maps_as_a_contiguous_literal():
    result = prepare('до https://example.org после')
    assert result == 'до после'
    assert result.original_span(0, len(result)) is None


def test_dataset_version_and_annotation_safety():
    row = prepare_row({'text': 'Письмо https://example.org', 'labels': []})
    assert row['text'] == 'Письмо'
    assert prepare_row(row) == row
    assert dataset_version([row]) == VERSION
    with pytest.raises(ValueError):
        prepare_row({'text': 'Письмо', 'span_annotation_status': 'complete'})
    with pytest.raises(ValueError):
        dataset_version([row, {'text': 'legacy'}])
    with pytest.raises(ValueError):
        prepare_row({'text': 'x', 'text_preparation_version': 'future'})


def test_shared_mime_representations_and_preserved_quotation():
    from email.message import EmailMessage
    from app.semantic_text import body_representations

    msg = EmailMessage()
    msg['Subject'] = 'Тест'
    msg.set_content('Цена 500 ₽\n> Цитата\n> Цитата')
    msg.add_alternative('<p>Цена 500 ₽</p><p>&gt; Цитата</p><p>&gt; Цитата</p>', subtype='html')
    source, representations = body_representations(msg.as_bytes())
    result = prepare(source, representations=representations)
    assert result.count('Цена') == 1
    assert result.count('Цитата') == 2
    assert result.stats['excluded_duplicates'] == 1


def test_runtime_cleans_before_model_and_preserves_safe_coordinates(monkeypatch):
    import sys
    from types import SimpleNamespace as NS
    from app.ml_runtime import infer_models

    received = []
    def binary(artifact, text, category, threshold, **kwargs):
        received.append(text)
        a = text.index('Угроза')
        return {'category': category, 'confidence': .8, 'threat_spans': [{'start': a, 'end': a + 6, 'text': 'Угроза'}]}
    monkeypatch.setitem(sys.modules, 'app.ml_engines', NS(infer_binary=binary))
    monkeypatch.setitem(sys.modules, 'pipeline.trial_progress', NS(observed_call=lambda title, engine, f, *a, **kw: f(*a, **kw)))
    model = NS(id='model', engine='rubert-multitask', category_id='test', metrics={'threshold': .7}, artifact=b'test')
    raw = 'https://test.org/tracking\nУгроза 😀'
    predictions, errors = infer_models([model], raw)
    assert not errors
    assert received == ['Угроза 😀']
    prediction = predictions[0]
    mapped = prediction['original_threat_spans'][0]
    assert raw[mapped['start']:mapped['end']] == 'Угроза'
    assert prediction['model_input_text'] == 'Угроза 😀'


def test_model_package_version_contract():
    from app.trainer_package import validate_model
    meta = {'format': 1, 'engine': 'rubert', 'category_id': 'threat', 'categories': ['threat'],
            'thresholds': [.7], 'eligible': False, 'versions': {},
            'metrics': {'labels': ['threat'], 'threshold': .7, 'text_preparation_version': VERSION},
            'text_preparation_version': VERSION}
    validate_model(meta)
    with pytest.raises(ValueError):
        validate_model({**meta, 'text_preparation_version': 'future'})
    with pytest.raises(ValueError):
        validate_model({**meta, 'text_preparation_version': None})


def test_prepared_dataset_is_not_cleaned_a_second_time():
    from app.semantic_text import dataset_text
    row = prepare_row({'text': 'Буквально &lt;script&gt;цитата&lt;/script&gt;', 'labels': []})
    assert prepare(dataset_text(row)) == row['text']
    with pytest.raises(ValueError):
        dataset_version([{**row, 'text': 'changed'}])