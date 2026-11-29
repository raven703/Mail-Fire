"""Offline GPU context research. Never trains or writes to input artifacts.

Context sizes include special tokens and optional repeated subject tokens.
Calibration and diagnostic inference are separate phases with a hashed lock.
"""
import argparse
import hashlib
import importlib.util
import json
import os
import pickle
import re
import shutil
import subprocess
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

SIZES = (128, 256, 512, 768, 1024, 1536, 2048)
COMBOS = ((128, 512), (128, 1024), (128, 2048), (256, 1024), (512, 2048), (128, 512, 2048))
ROOT = Path(__file__).resolve().parents[2]
HOME = Path.home() / 'mice-trainer-data'
FIN, PRICE = 'pack-ru2-financial-plans', 'pack-ru2-pricing'
MODELS = {'model-2': ('setfit', FIN), 'model-3': ('setfit', PRICE),
          'model-4': ('rubert', FIN), 'model-5': ('rubert', PRICE)}


def sha(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def read(path):
    return json.loads(Path(path).read_text())


def write(path, value):
    Path(path).write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + '\n')


def rows(path):
    return [json.loads(s) for s in Path(path).read_text(encoding='utf-8-sig').splitlines() if s.strip()]


def jsonl(path, records):
    with Path(path).open('w') as stream:
        for r in records:
            stream.write(json.dumps(r, ensure_ascii=False, allow_nan=False) + '\n')


def module(path):
    spec = importlib.util.spec_from_file_location(Path(path).stem, path)
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


def spans(count, budget):
    """50% overlap of body payload; odd payload budgets round step down."""
    if budget < 1:
        raise ValueError('Subject leaves no body token budget')
    if count == 0:
        return [(0, 0)]
    result = []
    for start in range(0, count, max(1, budget // 2)):
        result.append((start, min(count, start + budget)))
        if start + budget >= count:
            break
    return result


def aggregate(values, mode):
    values = sorted(values, reverse=True)
    if not values:
        raise ValueError('Empty aggregation')
    return values[0] if mode == 'max' else sum(values[:2]) / min(2, len(values))


def special_input(tokenizer, ids):
    """Exact single-sequence BERT layout, verified against the local tokenizer."""
    if tokenizer.num_special_tokens_to_add(False) != 2:
        raise ValueError('This module requires the preserved BERT single-sequence layout')
    probe = tokenizer('проверка', add_special_tokens=False, truncation=False)['input_ids']
    expected = [tokenizer.cls_token_id] + probe + [tokenizer.sep_token_id]
    if tokenizer('проверка', add_special_tokens=True, truncation=False)['input_ids'] != expected:
        raise ValueError('Unexpected tokenizer special-token layout')
    return [tokenizer.cls_token_id] + list(ids) + [tokenizer.sep_token_id]


def metric(truth, pred):
    counts = Counter(('T' if t == v else 'F') + ('P' if v else 'N') for t, v in zip(truth, pred))
    tp, fp, fn = counts['TP'], counts['FP'], counts['FN']
    return {**{k: counts[k] for k in ('TP', 'TN', 'FP', 'FN')}, 'n': len(truth),
            'precision': tp / (tp + fp) if tp + fp else 0.,
            'recall': tp / (tp + fn) if tp + fn else 0.,
            'f1': 2 * tp / (2 * tp + fp + fn) if 2 * tp + fp + fn else 0.}


def fit_threshold(values, truth):
    # Exact score thresholds with bit masks; no diagnostic labels enter this function.
    truthbits = sum(1 << i for i, t in enumerate(truth) if t)
    by_value = {}
    for i, v in enumerate(values):
        by_value[v] = by_value.get(v, 0) | (1 << i)
    mask = 0
    best = None
    for threshold in sorted(by_value, reverse=True):
        mask |= by_value[threshold]
        tp = (mask & truthbits).bit_count()
        fp = (mask & ~truthbits).bit_count()
        fn = truthbits.bit_count() - tp
        rank = (2 * tp / max(1, 2 * tp + fp + fn), tp / max(1, tp + fp), tp / max(1, tp + fn))
        if best is None or rank > best[0]:
            best = (rank, threshold)
    return best[1]


def ecdf(value, reference):
    # Frozen empirical score transform, independent of labels. Exact ties share rank.
    import bisect
    return bisect.bisect_right(reference, value) / len(reference)


def decide(record, config):
    if config['mode'] == 'priority':
        value = record['scores'][config['leader']]
        return value >= config['upper'] or (value >= config['lower'] and
            record['scores'][config['supporter']] >= config['support_threshold'])
    return record['scores'][config['feature']] >= config['threshold']


class Scorer:
    """Use existing ST pooling/normalization/head, or sequence classification head.

    Explicit IDs avoid decode/retokenize drift. Transformer hook verifies every
    nonpadding ID and sequence length; no stock 512-token helper is used here.
    """

    def __init__(self, folder, device, output):
        import torch
        sys.path.insert(0, str(ROOT))
        from app.ml_engines import _load_binary
        self.torch = torch
        self.meta = read(folder / 'training.json')
        artifact = folder / self.meta['artifact']
        assert sha(artifact) == self.meta['artifact_sha256']
        _, self.model, self.tokenizer = _load_binary(sha(artifact), artifact.read_bytes())
        self.engine = self.meta['engine']
        if self.engine == 'setfit':
            self.body = self.model.model_body.to(device).eval()
            self.tokenizer = self.body.tokenizer
            self.transformer = self.body[0].auto_model
        else:
            self.body = self.model.to(device).eval()
            self.transformer = self.body
        self.device = device
        self.limit = int(self.transformer.config.max_position_embeddings)
        self.special = self.tokenizer.num_special_tokens_to_add(False)
        self.expected = None
        self.checked = Counter()
        self.observed = Counter()

        def hook(_model, args):
            ids = args[0]
            actual = [v[v != self.tokenizer.pad_token_id].detach().cpu().tolist() for v in ids]
            self.observed.update(map(len, actual))
            if self.expected is not None:
                assert actual == self.expected, 'Hidden truncation or changed input IDs'
                self.checked.update(map(len, actual))
        embeddings = self.transformer.embeddings if self.engine == 'setfit' else self.transformer.bert.embeddings
        # ST invokes model.forward directly, bypassing model.__call__ hooks.
        # Word embeddings are called through nn.Module.__call__ in both engines.
        self.handle = embeddings.word_embeddings.register_forward_pre_hook(hook)
        self.before = self.state_hash()
        self.head_before = hashlib.sha256(pickle.dumps(self.model.model_head)).hexdigest() if self.engine == 'setfit' else None
        self.audit = dict(metadata=self.meta, max_position_embeddings=self.limit,
            position_embedding_rows=self.transformer.get_submodule('embeddings.position_embeddings').num_embeddings
                if self.engine == 'setfit' else self.transformer.bert.embeddings.position_embeddings.num_embeddings,
            model_max_length=self.tokenizer.model_max_length,
            tokenizer_init_max_length=self.tokenizer.init_kwargs.get('max_length'),
            max_seq_length=self.body.max_seq_length if self.engine == 'setfit' else None,
            special_tokens=self.special, requested=list(SIZES), supported=[s for s in SIZES if s <= self.limit],
            training_context_reconstructed=2048 if self.engine == 'setfit' else 512,
            training_context_evidence='SetFit max_length=None; base sentence_bert_config=2048; saved tokenizer limit=2048'
                if self.engine == 'setfit' else 'app/ml_engines.py BinaryData explicitly max_length=512',
            training_context_limitation='Configured ceiling reconstructed from preserved source/base/library, not a historical tensor trace',
            device=device, dtype=str(next(self.transformer.parameters()).dtype), initial_state_sha256=self.before)
        # Probe native path separately, including a tail beyond 512 tokens.
        text = 'финансовый план ' * 1300
        self.observed.clear()
        if self.engine == 'setfit':
            self.model.predict_proba([text], batch_size=1, show_progress_bar=False)
        else:
            from app.ml_engines import _scores
            _scores('rubert', self.model, [text], self.tokenizer)
        self.audit['native_probe_observed_lengths'] = dict(self.observed)
        expected_native = 2048 if self.engine == 'setfit' else 512
        assert self.observed[expected_native] == 1, 'Native context probe was not observed'
        # Explicit-ID scoring must match native tokenizer/scoring at native limit.
        parity_text = 'Планируем внутренний бюджет на следующий год: 25 миллионов рублей.'
        if self.engine == 'setfit':
            native = float(self.model.predict_proba([parity_text], batch_size=1, show_progress_bar=False)[0][1])
        else:
            native = float(_scores('rubert', self.model, [parity_text], self.tokenizer)[0])
        explicit = self.score([self.tokenizer(parity_text, truncation=False)['input_ids']])[0]
        assert abs(native-explicit) < 2e-5, ('Native/explicit scoring parity', native, explicit)
        self.audit['native_explicit_parity'] = dict(native=native, explicit=explicit, tolerance=2e-5)
        self.audit['context_probes'] = []
        ids = self.tokenizer(text, add_special_tokens=False, truncation=False)['input_ids']
        for size in self.audit['supported']:
            v = special_input(self.tokenizer, ids[:size-self.special])
            self.score([v])
            tail = v.copy()
            tail[-2] = self.tokenizer.convert_tokens_to_ids('бюджет')
            if tail[-2] == v[-2]:
                tail[-2] = self.tokenizer.unk_token_id
            a, b = self.score([v, tail])
            self.audit['context_probes'].append(dict(size=size, actual_tokens=len(v), first_score=a,
                changed_tail_score=b, tail_score_delta=b-a, actual_ids_verified=True))
        write(output, self.audit)

    def state_hash(self):
        h = hashlib.sha256()
        for name, tensor in self.body.state_dict().items():
            h.update(name.encode())
            h.update(tensor.detach().cpu().contiguous().numpy().tobytes())
        return h.hexdigest()

    def score(self, sequences):
        output = []
        torch = self.torch
        # Small fixed batch supports full 2048-token attention on the available GPU.
        for start in range(0, len(sequences), 2):
            batch = sequences[start:start+2]
            assert all(self.special <= len(v) <= self.limit for v in batch)
            self.expected = batch
            tokens = self.tokenizer.pad({'input_ids': batch}, padding=True, return_tensors='pt')
            tokens = {k: v.to(self.device) for k, v in tokens.items()}
            with torch.inference_mode():
                if self.engine == 'setfit':
                    embedding = self.body(tokens)['sentence_embedding'].cpu().numpy()
                    values = self.model.model_head.predict_proba(embedding)[:, 1].tolist()
                else:
                    values = torch.softmax(self.body(**tokens).logits, dim=-1)[:, 1].cpu().tolist()
            self.expected = None
            output.extend(map(float, values))
        return output

    def finish(self, path):
        assert sum(self.checked.values()) > 0, 'No actual input tensors verified'
        after = self.state_hash()
        assert after == self.before
        if self.engine == 'setfit':
            assert hashlib.sha256(pickle.dumps(self.model.model_head)).hexdigest() == self.head_before
        self.audit.update(final_state_sha256=after, unchanged_weights=True,
                          checked_input_lengths=dict(self.checked), checked_sequences=sum(self.checked.values()))
        write(path, self.audit)
        self.handle.remove()


def infer(scorer, data, dest, paragraphs_limit):
    result = []
    tok = scorer.tokenizer
    for index, row in enumerate(data):
        body = row['body'].strip()
        subject = row['subject'].strip()
        encoded = tok(body, add_special_tokens=False, truncation=False, return_offsets_mapping=True)
        ids, offsets = encoded['input_ids'], encoded['offset_mapping']
        prefixes = {'body': [], 'subject': tok(subject + '\n', add_special_tokens=False, truncation=False)['input_ids']}
        sequences, variants = [], {}
        for size in scorer.audit['supported']:
            for theme, prefix in prefixes.items():
                budget = size - scorer.special - len(prefix)
                if budget < 1:
                    raise ValueError(f"Subject exceeds context budget: {row['id']} {size}")
                ranges = spans(len(ids), budget)
                whole = special_input(tok, (prefix + ids)[:size-scorer.special])
                variants[f'{size}.{theme}.whole'] = [len(sequences)]
                sequences.append(whole)
                key = f'{size}.{theme}.windows'
                variants[key] = []
                covered = set()
                for a, b in ranges:
                    covered.update(range(a, b))
                    variants[key].append(len(sequences))
                    sequences.append(special_input(tok, prefix + ids[a:b]))
                assert len(covered) == len(ids)
        # Native-limit paragraph control with exact original text retokenization.
        paragraphs = [(m.start(), m.end()) for m in re.finditer(r'\S(?:.*?\S)?(?=\n\s*\n|$)', body, re.S)]
        for theme in prefixes:
            prefix = subject + '\n' if theme == 'subject' else ''
            budget = paragraphs_limit - scorer.special - len(prefixes[theme]) - 2
            if budget < 8:
                raise ValueError('Paragraph subject exceeds safe budget')
            key = f'paragraph.{theme}.windows'
            variants[key] = []
            for a, b in paragraphs:
                tokens = tok(prefix + body[a:b], add_special_tokens=True, truncation=False)['input_ids']
                if len(tokens) <= paragraphs_limit:
                    cuts = [(a, b)]
                else:
                    local = tok(body[a:b], add_special_tokens=False, truncation=False, return_offsets_mapping=True)['offset_mapping']
                    cuts = [(a+local[x][0], a+local[y-1][1]) for x, y in spans(len(local), budget)]
                for x, y in cuts:
                    v = tok(prefix + body[x:y], add_special_tokens=True, truncation=False)['input_ids']
                    assert len(v) <= paragraphs_limit
                    variants[key].append(len(sequences))
                    sequences.append(v)
        # Deduplicate identical inputs, but retain every original view/window index.
        unique = list(dict.fromkeys(map(tuple, sequences)))
        scored = dict(zip(unique, scorer.score([list(v) for v in unique])))
        values = [scored[tuple(v)] for v in sequences]
        features = {}
        evidence = {}
        for key, ix in variants.items():
            vv = [values[i] for i in ix]
            evidence[key] = [dict(score=values[i], tokens=len(sequences[i])) for i in ix]
            if key.endswith('.whole'):
                features[key] = vv[0]
            else:
                for agg in ['max', 'top2_mean']:
                    features[key + '.' + agg] = aggregate(vv, agg)
        record = {k: row[k] for k in ['id', 'group_id', 'subject', 'body', 'labels']}
        record.update(body_tokens=len(ids), subject_tokens=len(prefixes['subject']), scores=features,
                      windows=evidence, body_token_offsets=offsets,
                      safety_type=row.get('safety_type'), industry=row.get('industry'))
        result.append(record)
        if (index+1) % 50 == 0:
            print(dest.name, index+1, flush=True)
    jsonl(dest, result)
    return result


def add_multiscale(records, references=None):
    keys = list(records[0]['scores'])
    if references is None:
        references = {k: sorted(r['scores'][k] for r in records) for k in keys if not k.startswith('paragraph')}
    for r in records:
        for key, reference in references.items():
            r['scores']['rank.'+key] = ecdf(r['scores'][key], reference)
        for combo in COMBOS:
            for theme in ['body', 'subject']:
                for view in ['whole', 'windows.max', 'windows.top2_mean']:
                    source = [f'{s}.{theme}.{view}' for s in combo]
                    if not all(k in r['scores'] for k in source):
                        continue
                    for transform in ['raw', 'ecdf']:
                        v = [r['scores'][k if transform == 'raw' else 'rank.'+k] for k in source]
                        base = f"multi.{'+'.join(map(str,combo))}.{theme}.{view}.{transform}"
                        r['scores'][base+'.max'] = max(v)
                        r['scores'][base+'.mean'] = sum(v)/len(v)
    return references


def calibrate(records, category):
    truth = [category in r['labels'] for r in records]
    configs = {}
    for feature in records[0]['scores']:
        if feature.startswith('rank.'):
            continue
        configs[feature] = dict(mode='threshold', feature=feature,
            threshold=fit_threshold([r['scores'][feature] for r in records], truth))
    # Same-model scales are not independent detector families. This explicitly
    # studies asymmetric cross-scale corroboration, not independent confirmation.
    n = len(records)
    truthbits = sum(1 << i for i, t in enumerate(truth) if t)
    priority = module(Path(__file__).with_name('priority_detection.py'))
    masks = {}
    def options(feature):
        if feature not in masks:
            values = [r['scores'][feature] for r in records]
            thresholds = priority.thresholds(values, None, 21)
            masks[feature] = [(t, sum(1 << i for i, v in enumerate(values) if v >= t)) for t in thresholds]
        return masks[feature]
    def rank(bits):
        m = priority.metrics(bits, truthbits, n)
        return m['f1'], m['precision'], m['recall']
    for combo in COMBOS:
        for theme in ['body', 'subject']:
            for view in ['whole', 'windows.max', 'windows.top2_mean']:
                features = [f'{s}.{theme}.{view}' for s in combo]
                if not all(f in records[0]['scores'] for f in features):
                    continue
                best = None
                for leader in features:
                    other = [f for f in features if f != leader]
                    # For a three-scale candidate supporter is max of frozen ECDF
                    # ranks of the other two, not equal votes or raw-score mixing.
                    sup = other[0]
                    if len(other) > 1:
                        sup = 'support.rankmax.' + '.'.join(other)
                        for r in records:
                            r['scores'][sup] = max(r['scores']['rank.'+f] for f in other)
                    for j, (high, hb) in enumerate(options(leader)):
                        hm = priority.metrics(hb, truthbits, n)
                        if hb.bit_count() < 10 or hm['precision'] < .95:
                            continue
                        for low, lb in options(leader)[:j]:
                            medium = lb & ~hb
                            for cutoff, sb in options(sup):
                                rescued = medium & sb
                                if not rescued:
                                    continue
                                ranking = rank(hb | rescued)
                                if best is None or ranking > best[0]:
                                    best = (ranking, dict(mode='priority', leader=leader, lower=low, upper=high,
                                        supporter=sup, supporter_components=other,
                                        support_threshold=cutoff, high_min_precision=.95, high_min_predictions=10))
                if best:
                    key = f"priority.{'+'.join(map(str,combo))}.{theme}.{view}"
                    configs[key] = best[1]
    return configs


def restore_supporters(records, configs):
    for cfg in configs.values():
        if cfg['mode'] == 'priority' and len(cfg['supporter_components']) > 1:
            for r in records:
                r['scores'][cfg['supporter']] = max(r['scores']['rank.'+k] for k in cfg['supporter_components'])


def evaluate(records, configs, category, baseline):
    truth = [category in r['labels'] for r in records]
    basepred = [decide(r, baseline) for r in records]
    results, predictions, errors = {}, {}, []
    groups = {'all': list(range(len(records))),
              'short_le128': [i for i,r in enumerate(records) if r['body_tokens'] <= 128],
              'medium_129_512': [i for i,r in enumerate(records) if 128 < r['body_tokens'] <= 512],
              'long_gt512': [i for i,r in enumerate(records) if r['body_tokens'] > 512],
              'very_long_gt1024': [i for i,r in enumerate(records) if r['body_tokens'] > 1024]}
    for key, cfg in configs.items():
        pred = [decide(r, cfg) for r in records]
        predictions[key] = pred
        m = metric(truth, pred)
        m['strata'] = {name: metric([truth[i] for i in ix], [pred[i] for i in ix]) for name, ix in groups.items()}
        m['additional_TP_ids'] = [r['id'] for r,t,b,v in zip(records,truth,basepred,pred) if t and v and not b]
        m['new_FP_ids'] = [r['id'] for r,t,b,v in zip(records,truth,basepred,pred) if not t and v and not b]
        m['lost_TP_ids'] = [r['id'] for r,t,b,v in zip(records,truth,basepred,pred) if t and b and not v]
        m['removed_FP_ids'] = [r['id'] for r,t,b,v in zip(records,truth,basepred,pred) if not t and b and not v]
        if cfg['mode'] == 'priority':
            high = [r['scores'][cfg['leader']] >= cfg['upper'] for r in records]
            m['high_branch'] = metric(truth, high)
            m['corroborated'] = metric(truth, [v and not h for v,h in zip(pred,high)])
        results[key] = m
        for r,t,v in zip(records,truth,pred):
            if t != v:
                features = [cfg['feature']] if cfg['mode']=='threshold' else [cfg['leader'],cfg['supporter']]
                errors.append(dict(id=r['id'], category=category, configuration=key, error='FP' if v else 'FN',
                    subject=r['subject'], labels=r['labels'], body_tokens=r['body_tokens'],
                    scores={f:r['scores'][f] for f in features}))
    return results, predictions, errors


def audit_inputs(args, out):
    protected = {}
    for root in [args.models, args.development.parent, args.diagnostic.parent,
                 HOME/'research/RU4-hybrid-iteration1', HOME/'research/RU4-hybrid-iteration2',
                 HOME/'research/priority-two-threshold', HOME/'datasets', Path.home()/'Mice/Trainer']:
        if root.exists():
            for f in root.rglob('*'):
                if f.is_file():
                    protected[str(f)] = sha(f)
    write(out/'protected-inputs.json', protected)
    return protected


def render(out, summary, lock, audits):
    names = {FIN:'Финансовые планы', PRICE:'Коммерческие условия'}
    lines = ['# MICE Trainer: размеры контекста и многомасштабное обнаружение',
        '## Методика и ограничения',
        'Реальные FP32-прогоны четырёх сохранённых B6000 моделей без переобучения. GPU и точные версии — environment.json. '
        'Подбор только B-500-New; B1000-A-100 только диагностика после хешированной фиксации настроек. '
        'Свежий независимый B1000-B локально не найден; слепая итоговая проверка не выполнена. '
        'Рабочий MICE, исходные корпуса, веса и прежние результаты не менялись. Равноправного голосования нет.',
        'Размер = полная длина входа, включая [CLS]/[SEP] и тему. При whole берётся префикс письма; '
        'при windows полное покрытие body token IDs с шагом floor(payload_budget/2), тема повторяется в каждом окне. '
        'В max/top2_mean входят все окна, при одном окне обе агрегации равны. Контроль paragraph сохраняет прежний '
        'native-limit подход (SetFit 2048, RuBERT 512), исходные кэши не перезаписываются. '
        'Токены подаются явно без декодирования и повторной токенизации; hook проверяет точные input IDs на входе Transformer.',
        'Raw max/mean сравниваются с ECDF max/mean: empirical CDF заморожена на B500 для каждого масштаба отдельно, '
        'без использования labels; это выравнивание распределений, НЕ калибровка вероятностей. '
        'Порог каждого scalar-варианта — лучший B500 F1 по всем уникальным оценкам. '
        'Приоритетные варианты: одно ведущее окно, верхний порог принимает самостоятельно, '
        'средний требует поддержки другого масштаба той же модели; семейства НЕ независимы. '
        'Для трёх масштабов supporter — max ECDF двух остальных. Верхняя ветвь требует ≥95% Precision и ≥10 '
        'срабатываний на B500; поиск по 21 score-квантилю. Это ограниченный поиск, не доказательство глобального оптимума. '
        'Отбор моделей и настроек по диагностике запрещён. Большое число конфигураций создаёт риск development-overfitting.',
        'Страты по числу токенов body без specials: short ≤128, medium 129–512, long >512, very_long >1024 '
        '(последняя вложена в long). Нулевые P/R/F1 пустых страт не означают плохое качество; support/n обязательны. '
        'Даже несколько десятков длинных положительных примеров недостаточны для уверенной гарантии ≥95%.',
        '## Проверка фактических ограничений']
    for mid, audit in audits.items():
        lines += [f"### {mid}: {audit['metadata']['engine']} / {names[audit['metadata']['category_id']]}",
            f"max_position_embeddings={audit['max_position_embeddings']}; фактическая таблица позиций="
            f"{audit['position_embedding_rows']}; tokenizer.model_max_length={audit['model_max_length']}; "
            f"max_seq_length={audit['max_seq_length']}; tokenizer init max_length={audit['tokenizer_init_max_length']}; "
            f"special tokens={audit['special_tokens']}. Обучение: восстановленный configured ceiling="
            f"{audit['training_context_reconstructed']}; {audit['training_context_limitation']}. "
            f"Native probe lengths={audit['native_probe_observed_lengths']}. "
            f"Проверено {audit['checked_sequences']} последовательностей; веса неизменны."]
    for mid, model_summary in summary['models'].items():
        cfgs = lock['models'][mid]
        lines += [f"## {mid}: {MODELS[mid][0]} / {names[MODELS[mid][1]]}",
                  '### Выбор только на B500', '```json\n'+json.dumps(cfgs['selected'],ensure_ascii=False,indent=2)+'\n```']
        for role in ['development','diagnostic']:
            allm = model_summary[role]
            selected = cfgs['selected_keys']
            lines += [f'### {role}: основные результаты',
                '| Вариант | P | R | F1 | TP | TN | FP | FN |', '|---|---:|---:|---:|---:|---:|---:|---:|']
            for key in dict.fromkeys(['512.subject.whole', 'paragraph.subject.windows.top2_mean',
                                     selected['single'],selected['multiscale'],selected['overall']]):
                m = allm[key]
                lines.append('| '+key+' | '+' | '.join(f'{m[k]*100:.2f}%' for k in ['precision','recall','f1'])+
                             ' | '+' | '.join(str(m[k]) for k in ['TP','TN','FP','FN'])+' |')
            key = selected['overall']
            lines += ['### Страты для зафиксированного overall',
                '| Страта | N | Positive | P | R | F1 | TP | TN | FP | FN |',
                '|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|']
            for group, m in allm[key]['strata'].items():
                lines.append(f"| {role}/{group} | {m['n']} | {m['TP']+m['FN']} | "+
                    ' | '.join(f'{m[k]*100:.2f}%' for k in ['precision','recall','f1'])+' | '+
                    ' | '.join(str(m[k]) for k in ['TP','TN','FP','FN'])+' |')
            lines += [f"Дополнительно обнаруженные TP против native 512.subject.whole: {allm[key]['additional_TP_ids']}; "
                      f"новые FP: {allm[key]['new_FP_ids']}; потерянные TP: {allm[key]['lost_TP_ids']}."]
        lines += ['### Контекст whole с темой (B500 / диагностика)',
                  '| Размер | B500 P/R/F1 | Diagnostic P/R/F1 |', '|---|---|---|']
        for size in SIZES:
            key=f'{size}.subject.whole'
            if key in model_summary['development']:
                lines.append(f'| {size} | '+' | '.join('/'.join(f'{model_summary[role][key][k]*100:.2f}'
                    for k in ['precision','recall','f1']) for role in ['development','diagnostic'])+' |')
    lines += ['## Все конфигурации',
              'Полные таблицы по каждому model/config/role — ALL-CONFIGURATIONS.md. '
              'summary.json включает все метрики и страты, ID новых TP/FP, потери TP и удалённые FP. '
              'predictions-all.jsonl содержит scores, решения всех конфигураций и исходные labels для каждого письма. '
              'errors.jsonl содержит все configuration×letter FP/FN; их нельзя суммировать как число уникальных ошибок.',
              '## Сравнение с предыдущими исследованиями',
              'previous-best-comparison.json — точный повторный подсчёт замороженных предыдущих приоритетных '
              'конфигураций и лучших из проверенных отдельных нейросетевых признаков на тех же исходных метках, '
              'без нового подбора на диагностике. Это сравнительные кандидаты, не новая независимая оценка.',
              '## Вывод',
              'Победители в detection-config.json выбраны исключительно по B500. Лучший контекст на development '
              'не является доказанным оптимальным для реальной почты; вывод об обобщении ограничен отсутствием '
              'свежего корпуса и малым числом длинных писем. Даже при достижении ≥95% на B500 требуются '
              'слепая проверка и ревью. Не переносить настройки в рабочий MICE автоматически.']
    rendered = ''
    for block in lines:
        previous = rendered.rstrip().split('\n')[-1] if rendered else ''
        rendered += ('\n' if block.startswith('|') and previous.startswith('|') else '\n\n') + block
    (out/'REPORT.md').write_text(rendered.lstrip()+'\n')
    full = ['# Все контекстные конфигурации',
        '| Model | Role | Configuration | P | R | F1 | TP | TN | FP | FN |',
        '|---|---|---|---:|---:|---:|---:|---:|---:|---:|']
    for mid, ms in summary['models'].items():
        for role in ['development','diagnostic']:
            for key,m in ms[role].items():
                full.append(f'| {mid} | {role} | {key} | '+ ' | '.join(f'{m[k]*100:.2f}%' for k in ['precision','recall','f1'])+
                    ' | '+' | '.join(str(m[k]) for k in ['TP','TN','FP','FN'])+' |')
    (out/'ALL-CONFIGURATIONS.md').write_text('\n'.join(full)+'\n')


def run(args):
    os.environ.update(HF_HUB_OFFLINE='1', TRANSFORMERS_OFFLINE='1', HF_DATASETS_OFFLINE='1',
                      TOKENIZERS_PARALLELISM='false')
    import importlib.metadata

    import torch
    torch.set_num_threads(2)
    torch.manual_seed(42)
    if args.device == 'cuda' and not torch.cuda.is_available():
        raise RuntimeError('CUDA requested but unavailable')
    args.output.mkdir(parents=True, exist_ok=False)
    out = args.output
    protected = audit_inputs(args, out)
    shutil.copyfile(__file__, out/'multiscale_context.py')
    shutil.copyfile(Path(__file__).with_name('priority_detection.py'), out/'priority_detection.py')
    write(out/'environment.json', dict(python=sys.version, device=args.device,
        gpu=torch.cuda.get_device_name(0) if args.device=='cuda' else None,
        versions={n:importlib.metadata.version(n) for n in ['torch','transformers','setfit','sentence-transformers','numpy','scikit-learn']},
        git_head=subprocess.check_output(['git','-C',str(ROOT),'rev-parse','HEAD'],text=True).strip()))
    development = rows(args.development)
    pri = module(Path(__file__).with_name('priority_detection.py'))
    _, dev_provenance = pri.read_rows(args.development)
    lock = dict(schema=1, development=dev_provenance, sizes=list(SIZES), combos=list(COMBOS), models={},
                method='No retraining; exact single thresholds; same-model priority with 21-point grids',
                source_sha256=sha(Path(__file__)), frozen_before_diagnostic=True)
    # Phase 1: all four B500 runs and all selection, before any diagnostic inference.
    devdata = {}
    audits = {}
    for mid, (engine, category) in MODELS.items():
        print('DEVELOPMENT', mid, flush=True)
        scorer = Scorer(args.models/mid, args.device, out/f'{mid}-audit.json')
        records = infer(scorer, development, out/f'{mid}-development-raw.jsonl', 2048 if engine=='setfit' else 512)
        scorer.finish(out/f'{mid}-audit.json')
        audits[mid] = scorer.audit
        references = add_multiscale(records)
        configs = calibrate(records, category)
        restore_supporters(records, configs)
        truth = [category in r['labels'] for r in records]
        def rank(key):
            m = metric(truth, [decide(r,configs[key]) for r in records])
            return m['f1'], m['precision'], m['recall']
        single = [k for k in configs if not k.startswith(('multi.','priority.'))]
        multi = [k for k in configs if k.startswith(('multi.','priority.'))]
        selected = {'single':max(single,key=rank), 'multiscale':max(multi,key=rank), 'overall':max(configs,key=rank)}
        lock['models'][mid] = dict(category=category, engine=engine, references=references, configurations=configs,
            selected_keys=selected, selected={k:configs[v] for k,v in selected.items()},
            model_sha256=scorer.meta['artifact_sha256'])
        devdata[mid] = records
        del scorer
    lock['frozen_at_utc'] = datetime.now(timezone.utc).isoformat()
    write(out/'detection-config.json', lock)
    frozen_hash = sha(out/'detection-config.json')
    write(out/'FROZEN.json', {'sha256':frozen_hash, 'time_utc':lock['frozen_at_utc']})
    print('FROZEN',frozen_hash,flush=True)
    diagnostic = rows(args.diagnostic)
    _, diag_provenance = pri.read_rows(args.diagnostic)
    pri.reject_overlap(dev_provenance, diag_provenance)
    summary = dict(models={}, development_n=len(development), diagnostic_n=len(diagnostic),
                   fresh_holdout='not found; diagnostic only', config_sha256=frozen_hash)
    allpred, allerrors = [], []
    for mid,(engine,category) in MODELS.items():
        print('DIAGNOSTIC',mid,flush=True)
        scorer = Scorer(args.models/mid,args.device,out/f'{mid}-diagnostic-audit.json')
        diag = infer(scorer,diagnostic,out/f'{mid}-diagnostic-raw.jsonl',2048 if engine=='setfit' else 512)
        scorer.finish(out/f'{mid}-diagnostic-audit.json')
        cfg = lock['models'][mid]
        add_multiscale(diag,cfg['references'])
        restore_supporters(diag,cfg['configurations'])
        ms = {}
        for role,records in [('development',devdata[mid]),('diagnostic',diag)]:
            results,predictions,errors = evaluate(records,cfg['configurations'],category,cfg['configurations']['512.subject.whole'])
            ms[role] = results
            for i,r in enumerate(records):
                allpred.append(dict(model=mid,role=role,**r,decisions={key:v[i] for key,v in predictions.items()}))
            allerrors.extend(dict(model=mid,role=role,**e) for e in errors)
        summary['models'][mid]=ms
        del scorer
    assert sha(out/'detection-config.json') == frozen_hash
    write(out/'summary.json',summary)
    jsonl(out/'predictions-all.jsonl',allpred)
    jsonl(out/'errors.jsonl',allerrors)
    # Previous configs are evaluated unchanged using their own preserved scores.
    previous = args.previous
    if previous.exists():
        oldlock=read(previous/'detection-config.json')
        comparison={}
        for role,filename in [('development','development-scores.jsonl'),('diagnostic','diagnostic-scores.jsonl')]:
            old=rows(previous/filename)
            comparison[role]={'previous_priority':pri.evaluate(old,oldlock['categories'])}
        write(out/'previous-best-comparison.json',comparison)
    render(out,summary,lock,audits)
    changed=[f for f,digest in protected.items() if sha(f)!=digest]
    assert not changed, changed
    write(out/'verification.json',dict(protected_files=len(protected),changed_inputs=changed,
        diagnostic_overlap='PASS id/group/normalized text', config_unchanged_after_diagnostic=True,
        real_gpu_inference=args.device=='cuda', all_requested_contexts_run=True))
    write(out/'SHA256SUMS.json',{str(f.relative_to(out)):sha(f) for f in out.rglob('*') if f.is_file() and f.name!='SHA256SUMS.json'})
    (out/'COMPLETE').write_text('Stage 1 research only. No production changes.\n')
    print('COMPLETE',out,flush=True)


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--models',type=Path,default=HOME/'output/B6000-20261128-five-models')
    parser.add_argument('--development',type=Path,default=HOME/'evaluation/B500-New/input/dataset.jsonl')
    parser.add_argument('--diagnostic',type=Path,default=HOME/'evaluation/B1000-A-100/input/dataset.jsonl')
    parser.add_argument('--previous',type=Path,default=HOME/'research/priority-two-threshold/run-20261129T070152835635Z')
    parser.add_argument('--device',choices=['cpu','cuda'],default='cuda')
    parser.add_argument('--output',type=Path,required=True)
    run(parser.parse_args(argv))


if __name__=='__main__':
    main()