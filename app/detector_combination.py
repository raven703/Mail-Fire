"""Category combination contract; rule IDs identify independent detectors."""
import math


def validate(config, rule_ids=None):
    if not isinstance(config, dict) or set(config) != {'leader', 'supporter', 'upper', 'lower', 'support_threshold'}:
        raise ValueError('Specify leading/confirming detectors and all three thresholds')
    if any(not isinstance(config[k], str) or not config[k] for k in ('leader', 'supporter')):
        raise ValueError('Select both detectors')
    if config['leader'] == config['supporter']:
        raise ValueError('Leading and confirming detectors must differ')
    if rule_ids is not None and not {config['leader'], config['supporter']} <= set(rule_ids):
        raise ValueError('Priority detectors must be enabled rules of this category')
    for key in ('upper', 'lower', 'support_threshold'):
        value = config[key]
        if type(value) not in (float, int) or not math.isfinite(value) or not 0 <= value <= 1:
            raise ValueError('Thresholds must be finite values in [0, 1]')
    if config['lower'] > config['upper']:
        raise ValueError('Lower threshold exceeds upper threshold')
    return dict(config)


def decide(scores, config):
    """Missing leading evidence never detects; high leading needs no supporter."""
    leader = scores.get(config['leader'])
    support = scores.get(config['supporter'])
    if leader is None:
        return False, 'leading_detector_unavailable'
    if leader >= config['upper']:
        return True, 'leading_above_upper'
    if leader < config['lower']:
        return False, 'leading_below_lower'
    return (support is not None and support >= config['support_threshold']), 'confirmation_required'