"""One effective ML cutoff, with explicit provenance and legacy compatibility."""


def uses_model_threshold(config):
    return config.get('model_thresholds', 'min_confidence' not in config) is True


def effective_threshold(config, prediction):
    if uses_model_threshold(config):
        value, source = prediction['threshold'], 'model'
    else:
        value, source = config.get('min_confidence', .7), 'rule'
    if type(value) not in (int, float) or not 0 <= value <= 1:
        raise ValueError('Invalid effective ML threshold')
    return float(value), source