"""Pure protocol tests; real inference is exercised by the research CLI."""
import importlib.util
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    'multiscale_context', Path(__file__).resolve().parents[1] / 'tools/mice-trainer/multiscale_context.py')
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


@pytest.mark.parametrize('count,budget', [(0, 126), (10, 126), (1000, 126), (2001, 511)])
def test_window_coverage(count, budget):
    windows = m.spans(count, budget)
    assert set(range(count)) == {i for a, b in windows for i in range(a, b)}
    assert all(b-a <= budget for a,b in windows)
    assert all(budget//2 == windows[i+1][0]-windows[i][0] for i in range(len(windows)-1))


def test_invalid_budget():
    with pytest.raises(ValueError):
        m.spans(100, 0)


def test_aggregations_and_empirical_rank():
    assert m.aggregate([.1, .9, .7], 'max') == .9
    assert m.aggregate([.1, .9, .7], 'top2_mean') == .8
    assert m.aggregate([.7], 'top2_mean') == .7
    assert m.ecdf(.4, [.1, .4, .4, .9]) == .75


def test_threshold_and_priority():
    values = [.1, .3, .8, .9]
    truth = [False, False, True, True]
    threshold = m.fit_threshold(values, truth)
    assert [v >= threshold for v in values] == truth
    cfg = dict(mode='priority', leader='a', lower=.3, upper=.8, supporter='b', support_threshold=.5)
    assert m.decide({'scores': {'a': .8, 'b': 0}}, cfg)
    assert m.decide({'scores': {'a': .3, 'b': .5}}, cfg)
    assert not m.decide({'scores': {'a': .2, 'b': 1}}, cfg)
    assert not m.decide({'scores': {'a': .3, 'b': .4}}, cfg)


def test_metrics_and_strata_empty():
    assert m.metric([], [])['n'] == 0
    result = m.metric([True, False, True, False], [True, True, False, False])
    assert all(result[k] == 1 for k in ['TP','TN','FP','FN'])
    assert result['f1'] == .5


def test_multiscale_transform_frozen():
    def records(values):
        return [{'scores': {'128.body.whole':a,'512.body.whole':b}} for a,b in values]
    dev = records([(.1,.2),(.4,.8)])
    reference = m.add_multiscale(dev)
    diag = records([(.3,.9)])
    m.add_multiscale(diag, reference)
    assert diag[0]['scores']['multi.128+512.body.whole.ecdf.mean'] == .75
    assert reference['128.body.whole'] == [.1,.4]


def test_bert_special_layout_and_limit():
    class Tokenizer:
        cls_token_id, sep_token_id = 2, 3

        def num_special_tokens_to_add(self, pair):
            return 2

        def __call__(self, text, add_special_tokens, truncation):
            return {'input_ids': [2, 90, 3] if add_special_tokens else [90]}

    result = m.special_input(Tokenizer(), [90] * 2046)
    assert len(result) == 2048
    assert result[0] == 2 and result[-1] == 3


def test_full_multiscale_matrix():
    records = [{'scores': {f'{size}.{theme}.{view}': size/4096 for size in m.SIZES
                for theme in ['body','subject'] for view in ['whole','windows.max','windows.top2_mean']}}]
    m.add_multiscale(records)
    assert sum(k.startswith('multi.') for k in records[0]['scores']) == 6*2*3*2*2