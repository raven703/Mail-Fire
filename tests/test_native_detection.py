"""Runtime contract tests: no server, model downloads or Trainer dependency."""
import hashlib
from types import SimpleNamespace as NS
from unittest.mock import patch

import pytest

from tests.category_detection_oracle import evaluate_groups
from app.detector_combination import decide, validate
from app.ml_context import aggregate, fragments, spans
from app.ml_context import validate as context_validate
from app.ml_runtime import infer_models


class Tokenizer:
    cls_token_id, sep_token_id = 2, 3

    def num_special_tokens_to_add(self, pair):
        return 2

    def build_inputs_with_special_tokens(self, ids):
        return [2] + ids + [3]

    def __call__(self, text, add_special_tokens, truncation, return_offsets_mapping=False):
        # One character/token keeps exact source offsets and separator behavior.
        result = {'input_ids': [ord(c)+10 for c in text]}
        if add_special_tokens:
            result['input_ids'] = self.build_inputs_with_special_tokens(result['input_ids'])
        if return_offsets_mapping:
            result['offset_mapping'] = [(i, i+1) for i in range(len(text))]
        return result


@pytest.mark.parametrize('size', [128, 256, 512, 768, 1024, 1536, 2048])
@pytest.mark.parametrize('mode', ['whole', 'paragraph', 'windows'])
def test_context_limits_offsets_and_coverage(size, mode):
    body = '  ' + 'a'*2600 + '\n\n' + 'b'*30 + '  '
    chunks = fragments(Tokenizer(), body, 'subject',
                       dict(text_mode=mode, context_size=size, include_subject=True), 2048)
    assert all(len(c['input_ids']) <= size for c in chunks)
    assert all(c['excerpt'] == body[c['start']:c['end']] for c in chunks)
    if mode != 'whole':
        covered = {i for c in chunks for i in range(c['start'], c['end'])}
        assert all(i in covered for i, v in enumerate(body) if not v.isspace())


@pytest.mark.parametrize('overlap', [0, .25, .5, .9])
def test_windows_no_gaps(overlap):
    assert {i for a, b in spans(999, 127, overlap) for i in range(a, b)} == set(range(999))


def test_historical_body128_is_not_total_context128():
    options = dict(text_mode='windows', context_size=128, include_subject=True,
                   overlap=.5, aggregation='top2_mean', semantics='body-windows-b1000-v1')
    text = '  '+'a'*260+'  '
    chunks = fragments(Tokenizer(), text, 'subject', options, 512)
    assert [(c['start'], c['end']) for c in chunks] == [(2, 130), (66, 194), (130, 258), (194, 262)]
    assert len(chunks[0]['input_ids']) == 128+len('subject\n')+2
    assert all(c['excerpt'] == text[c['start']:c['end']] for c in chunks)
    with pytest.raises(ValueError, match='B1000'):
        context_validate(options | {'overlap': .25})
    with pytest.raises(ValueError, match='512'):
        fragments(Tokenizer(), text, '', options, 128)


def test_historical_subject_bounded_retokenization():
    options = dict(text_mode='windows', context_size=128, include_subject=True,
                   semantics='body-windows-b1000-v1')
    chunks = fragments(Tokenizer(), 'a'*128, 's'*400, options, 512)
    assert len(chunks) > 1
    assert all(len(c['input_ids']) <= 512 for c in chunks)


def test_context_rejects_invalid_or_unsupported_without_hidden_truncation():
    for options in ({'context_size': 129}, {'overlap': 1}, {'overlap': float('nan')},
                    {'include_subject': 1}, {'aggregation': 'mean'}, {'extra': True}):
        with pytest.raises(ValueError):
            context_validate(options)
    with pytest.raises(ValueError, match='capacity'):
        fragments(Tokenizer(), 'text', '', dict(context_size=2048), 512)
    with pytest.raises(ValueError, match='Subject'):
        fragments(Tokenizer(), 'text', 's'*128, dict(context_size=128, include_subject=True), 2048)
    assert aggregate([.1, .7, .9], 'top2_mean') == .8
    assert aggregate([.3], 'top2_mean') == .3
    with pytest.raises(ValueError):
        aggregate([float('nan')], 'max')


CONFIG = dict(leader='lead', supporter='support', upper=.8, lower=.3, support_threshold=.5)


@pytest.mark.parametrize('scores,expected', [({'lead': .8}, True), ({'lead': .3, 'support': .5}, True),
    ({'lead': .3, 'support': .499}, False), ({'lead': .299, 'support': 1}, False),
    ({'lead': .7}, False), ({'support': 1}, False)])
def test_two_threshold_boundaries_and_missing(scores, expected):
    assert decide(scores, validate(CONFIG))[0] is expected


def test_priority_rule_scores_do_not_require_ordinary_model_threshold():
    category = NS(id='cat', mode='custom', match_mode='priority', combination=CONFIG)
    rules = [NS(id=key, kind='ml', title=key, risk=70,
                config={'min_confidence': .95, 'model_sha256': key*16}) for key in ('lead', 'support')]
    scores = {'cat': [{'confidence': .3, 'matched': False, 'model_sha256': 'lead'*16, 'rule_id': 'lead'},
                      {'confidence': .5, 'matched': False, 'model_sha256': 'support'*16, 'rule_id': 'support'}]}
    result = evaluate_groups([dict(category=category, rules=rules)], 'text', ml_scores=scores)
    assert len(result) == 2
    assert result[0]['combination']['scores'] == {'lead': .3, 'support': .5}
    assert not evaluate_groups([dict(category=category, rules=rules)], 'text', ml_scores=scores, available_engines={'keywords'})


def test_configured_rule_never_falls_back_to_legacy_predictions():
    sha = 'a'*64
    category = NS(id='cat', mode='custom', match_mode='any')
    rule = NS(id='lead', kind='ml', title='ML', risk=50, config={'model_sha256': sha})
    group = [dict(category=category, rules=[rule])]
    score = dict(confidence=.99, matched=True, model_sha256=sha)
    assert not evaluate_groups(group, '', ml_scores={'cat': [score]})
    assert evaluate_groups(group, '', ml_scores={'cat': [{**score, 'rule_id': 'lead'}]})


def test_inactive_explicit_model_does_not_change_legacy_category_behavior():
    raw = b'fixture'
    sha = hashlib.sha256(raw).hexdigest()
    model = NS(id='one', engine='setfit', category_id='cat', metrics={'threshold': .7}, artifact=raw, active=False)
    rules = [dict(id='lead', kind='ml', config={'model_sha256': sha, 'context': {'context_size': 128}})]
    with patch('app.ml_engines.infer_binary', return_value=dict(category='cat', confidence=.8, matched=True)) as infer:
        scores, errors = infer_models([model], 'body', subject='theme', rules=rules)
    assert not errors and len(scores) == 1 and scores[0]['rule_id'] == 'lead'
    assert infer.call_args.kwargs == {'options': {'context_size': 128}, 'subject': 'theme'}
    assert infer_models([model], 'body') == ([], [])


def test_explicit_failure_is_not_masked_by_successful_legacy_model():
    raw = b'fixture'
    sha = hashlib.sha256(raw).hexdigest()
    model = NS(id='one', engine='setfit', category_id='cat', metrics={'threshold': .7}, artifact=raw)
    rule = dict(id='lead', kind='ml', config={'model_sha256': sha, 'context': {'context_size': 2048}})
    with patch('app.ml_engines.infer_binary', side_effect=[ValueError('capacity'), dict(category='cat', confidence=.9, matched=True)]):
        scores, errors = infer_models([model], 'body', rules=[rule])
    assert errors[0]['rule_id'] == 'lead' and len(scores) == 1 and 'rule_id' not in scores[0]


def test_priority_high_leader_needs_no_support_and_does_not_emit_unmatched_support():
    category = NS(id='cat', mode='custom', match_mode='priority', combination=CONFIG)
    rules = [NS(id=key, kind='ml', title=key, risk=70, config={}) for key in ('lead', 'support')]
    result = evaluate_groups([dict(category=category, rules=rules)], '',
        ml_scores={'cat': [{'confidence': .8, 'matched': False}]})
    assert len(result) == 1 and result[0]['rule_id'] == 'lead'
    assert result[0]['combination']['reason'] == 'leading_above_upper'


def test_priority_horizon_can_confirm_below_its_standalone_threshold():
    category = NS(id='cat', mode='custom', match_mode='priority', combination=CONFIG)
    rules = [NS(id='lead', kind='keywords', title='Keyword', risk=50, config={'phrases': ['secret']}),
             NS(id='support', kind='horizon', title='NLI', risk=50, config={})]
    # Deterministic rule scores 1; force it into confirmation interval.
    category.combination = {**CONFIG, 'upper': 1., 'lower': .3}
    # Use Horizon as leading to exercise a real low NLI confidence.
    category.combination.update(leader='support', supporter='lead', upper=.9)
    result = evaluate_groups([dict(category=category, rules=rules)], 'secret',
        available_engines={'keywords', 'horizon'},
        ml_scores={'horizon:support': {'confidence': .3, 'matched': False, 'excerpt': 'secret'}})
    assert len(result) == 2
    assert result[0]['combination']['scores'] == {'support': .3, 'lead': 1.}