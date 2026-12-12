"""Predict with active global TF-IDF and independent per-category classifiers."""


def infer_models(active, text, *, rules=(), subject="", experimental=False):
    import hashlib

    from app.ml import infer
    from app.ml_engines import infer_binary
    from app.ml_thresholds import effective_threshold

    import copy
    import json

    predictions, errors, cache = [], [], {}
    # No textual evidence: do not classify a logo from the email subject alone.
    # Callers record the skipped document separately from actual engine errors.
    if not text.strip():
        return predictions, errors

    def raw(model, sha, options=None, subject=""):
        # Thresholds never change raw scores. Keep every computation input in
        # the request-local cache key, including subject and context options.
        key = (sha, model.engine, model.category_id, text, subject,
               json.dumps(options, sort_keys=True, separators=(',', ':')))
        if key not in cache:
            try:
                if model.engine == 'tfidf':
                    if model.category_id is not None or options is not None:
                        raise ValueError('TF-IDF must be global without BERT fragmentation')
                    cache[key] = infer(model.artifact, text)
                else:
                    cache[key] = [infer_binary(model.artifact, text, model.category_id,
                        float(model.metrics['threshold']), options=options, subject=subject)]
            except Exception as exc:
                cache[key] = exc
        if isinstance(cache[key], Exception):
            raise cache[key]
        return copy.deepcopy(cache[key])
    for model in active:
        try:
            development = bool(model.metrics.get('development_only') or model.engine == 'rubert-multitask')
            if model.metrics.get('smoke_only') and not experimental:
                raise ValueError('Smoke model is forbidden in policy inference')
            from app.model_cache import ArtifactRef
            sha = (model.artifact.sha256 if isinstance(model.artifact, ArtifactRef)
                   else hashlib.sha256(bytes(model.artifact)).hexdigest())
            for rule in rules:
                config = rule['config']
                if rule['kind'] != 'ml' or config.get('model_sha256') != sha:
                    continue
                try:
                    allowed_experiment = (development and not model.metrics.get('smoke_only')
                                          and config.get('allow_experimental') is True)
                    if development and not allowed_experiment:
                        raise ValueError('Explicit experimental rule consent required')
                    if not getattr(model, 'eligible', True) and not allowed_experiment:
                        raise ValueError('Model failed quality gate')
                    if model.engine == 'tfidf':
                        if 'context' in config:
                            raise ValueError('TF-IDF does not support BERT fragmentation')
                        outputs = raw(model, sha, subject=subject)
                    else:
                        outputs = raw(model, sha, config.get('context'), subject)
                    resolved = []
                    for prediction in outputs:
                        # Neural test/legacy predictions may omit the cutoff;
                        # the frozen model metadata remains authoritative.
                        base = {**prediction, 'threshold': prediction.get('threshold', model.metrics.get('threshold'))}
                        cutoff, source = effective_threshold(config, base)
                        resolved.append({**prediction, 'threshold': cutoff, 'threshold_source': source,
                                         'matched': prediction['confidence'] >= cutoff,
                                         'uncertain': abs(prediction['confidence'] - cutoff) < .1})
                    outputs = resolved
                    predictions.extend({**p, 'rule_id': rule['id'], 'model_sha256': sha,
                         'model_id': model.id, 'engine': model.engine,
                         'experimental': development} for p in outputs)
                except Exception as exc:
                    errors.append({'model_id': model.id, 'rule_id': rule['id'], 'engine': model.engine,
                                   'category_id': model.category_id, 'error': type(exc).__name__,
                                   **({'coverage': 'incomplete', 'reason': str(exc)}
                                      if model.engine == 'rubert-multitask' else {})})
            if not getattr(model, 'active', True):
                continue
            if development and not experimental:
                continue  # Experimental models are never selected automatically.
            if model.engine == "tfidf":
                if model.category_id is not None:
                    raise ValueError("TF-IDF model must be global")
                for prediction in raw(model, sha, subject=subject):
                    predictions.append(
                        {
                            **prediction,
                            'threshold_source': 'model',
                            "model_id": model.id,
                            "engine": "tfidf",
                            'model_sha256': sha,
                        }
                    )
            elif model.engine in {"setfit", "rubert", "rubert-multitask"} and model.category_id:
                prediction = raw(model, sha, subject=subject)[0]
                predictions.append({**prediction, 'threshold_source': 'model', "model_id": model.id, "engine": model.engine, 'model_sha256': sha})
            else:
                raise ValueError("Invalid ML model metadata")
        except Exception as exc:
            errors.append(
                {
                    "model_id": model.id,
                    "engine": model.engine,
                    "category_id": model.category_id,
                    "error": type(exc).__name__,
                    **({'coverage': 'incomplete', 'reason': str(exc)}
                       if model.engine == 'rubert-multitask' else {}),
                }
            )
    # Independent methods retain separate evidence; never average their scores.
    return predictions, errors
