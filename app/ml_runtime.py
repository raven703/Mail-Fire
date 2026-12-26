"""Predict with active global TF-IDF and independent per-category classifiers."""


def infer_models(active, text, *, rules=(), subject="", attachment=False, sample_limit=0, priority_spans=(), attachment_identity=None):
    import hashlib
    import os
    from time import monotonic
    from app.inference_diagnostics import failure

    from app.semantic_text import compatible, prepare

    text = prepare(text)
    subject = prepare(subject)

    from records import result_cache

    import copy
    import json

    from app.ml import infer
    from app.ml_engines import infer_binary
    from app.ml_thresholds import effective_threshold

    predictions, errors, cache = [], [], {}
    # No textual evidence: do not classify a logo from the email subject alone.
    # Callers record the skipped document separately from actual engine errors.
    if not text.strip():
        return predictions, errors

    def raw(model, sha, options=None, subject="", dual=None, exact_spans=()):
        # Dual mode changes the secondary pass, not the primary raw score.
        # Keep every computation input in
        # the request-local cache key, including subject and context options.
        inference_config = getattr(model, "inference_config", {}) or {}
        backend = inference_config.get("backend", "pytorch")
        variant_sha = inference_config.get("onnx", {}).get("sha256") if backend != "pytorch" else None
        sampling = sample_limit if attachment and model.engine == "rubert-multitask" and dual is None and backend == "pytorch" else 0
        key = (sha, backend, variant_sha, model.engine, model.category_id, text, subject, sampling,
               tuple((row['start'], row['end']) for row in priority_spans) if sampling else (),
               model.metrics.get('threshold'),
               json.dumps(options, sort_keys=True, separators=(',', ':')), dual,
               tuple((row['start'], row['end']) for row in exact_spans))
        if key not in cache:
            try:
                compatible(model.metrics.get('text_preparation_version'))
                from app.onnx_fp32 import reference
                selected = reference(inference_config, sha)
                def compute():
                    if selected is not None:
                        if model.engine == 'tfidf':
                            raise ValueError('TF-IDF does not support ONNX')
                        from app.onnx_fp32 import infer as infer_onnx
                        from pipeline.trial_progress import observed_call
                        return [observed_call(getattr(model, 'name', model.id), model.engine,
                            infer_onnx, selected, sha, model.engine, text, model.category_id,
                            float(model.metrics['threshold']), options=options, subject=subject,
                            dual=dual, exact_spans=exact_spans)]
                    elif model.engine == 'tfidf':
                        if model.category_id is not None or options is not None:
                            raise ValueError('TF-IDF must be global without BERT fragmentation')
                        from pipeline.trial_progress import observed_call
                        return observed_call(getattr(model, 'name', model.id), model.engine,
                                                  infer, model.artifact, text)
                    elif dual is not None:
                        from app.ml_engines import infer_binary_dual
                        if model.engine != 'rubert-multitask' or options is not None:
                            raise ValueError('Dual thresholds require an exact multi-task model without external windows')
                        from pipeline.trial_progress import observed_call
                        return [observed_call(getattr(model, 'name', model.id), model.engine,
                            infer_binary_dual, model.artifact, text, model.category_id,
                            float(model.metrics['threshold']), dual, exact_spans=exact_spans)]
                    else:
                        from pipeline.trial_progress import observed_call
                        return [observed_call(getattr(model, 'name', model.id), model.engine,
                            infer_binary, model.artifact, text, model.category_id,
                            float(model.metrics['threshold']), options=options, subject=subject,
                            **({"sample_limit": sampling, "priority_spans": priority_spans} if sampling else {}))]
                if attachment:
                    shared_key = result_cache.key("ml-v2", os.getenv("MICE_INFERENCE_CACHE_REVISION"),
                        [attachment_identity, sha, inference_config, model.engine, model.category_id,
                         hashlib.sha256(text.encode()).hexdigest(), str(subject), options, dual,
                         list(exact_spans), sampling, list(priority_spans) if sampling else [],
                         model.metrics.get("threshold"), model.metrics.get("text_preparation_version")])
                    cache[key] = result_cache.reuse(shared_key, "ml", compute, lambda output:
                        bool(output) and all("confidence" in p and p.get("coverage") not in {"incomplete", "sampled"}
                                             and not p.get("error") for p in output))
                else:
                    cache[key] = compute()
            except result_cache.CacheBusy:
                raise
            except Exception as exc:
                cache[key] = exc
            if not isinstance(cache[key], Exception):
                for prediction in cache[key]:
                    if model.engine != 'tfidf':
                        prediction.update(inference_backend=backend)
                        if variant_sha:
                            prediction.update(inference_artifact_sha256=variant_sha)
                    prediction.update(model_input_text=str(text), text_preparation=text.stats,
                                      text_preparation_version=text.stats.get('version'),
                                      span_source_text=str(text), span_coordinate_source='prepared_text',
                                      original_threat_spans=text.mapped_spans(prediction.get('threat_spans', [])))
        if isinstance(cache[key], Exception):
            raise cache[key]
        return copy.deepcopy(cache[key])
    for model in active:
        started = monotonic()
        try:
            if model.metrics.get('smoke_only'):
                raise ValueError('Smoke model is forbidden in policy inference')
            from app.model_cache import ArtifactRef
            sha = (model.artifact.sha256 if isinstance(model.artifact, ArtifactRef)
                   else hashlib.sha256(bytes(model.artifact)).hexdigest())
            for rule in rules:
                config = rule['config']
                if rule['kind'] != 'ml' or config.get('model_sha256') != sha:
                    continue
                rule_started = monotonic()
                try:
                    if config.get('dual_threshold') and (model.engine != 'rubert-multitask' or
                            config.get('model_thresholds') or 'min_confidence' not in config):
                        raise ValueError('Invalid dual threshold configuration')
                    if model.engine == 'tfidf':
                        if 'context' in config:
                            raise ValueError('TF-IDF does not support BERT fragmentation')
                        outputs = raw(model, sha, subject=subject)
                    else:
                        outputs = raw(model, sha, config.get('context'), subject,
                                      float(config['min_confidence']) if config.get('dual_threshold') else None,
                                      config.get('_context_spans', ()))
                    resolved = []
                    for prediction in outputs:
                        # Neural test/legacy predictions may omit the cutoff;
                        # the frozen model metadata remains authoritative.
                        base = {**prediction, 'threshold': prediction.get('threshold', model.metrics.get('threshold'))}
                        cutoff, source = effective_threshold(config, base)
                        resolved.append({**prediction, 'threshold': cutoff, 'threshold_source': source,
                                         'matched': None if prediction.get('coverage') == 'incomplete' or (prediction.get('coverage') == 'sampled' and prediction['confidence'] < cutoff) else prediction['confidence'] >= cutoff,
                                         'uncertain': prediction.get('coverage') == 'sampled' or abs(prediction['confidence'] - cutoff) < .1})
                    outputs = resolved
                    predictions.extend({**p, 'rule_id': rule['id'], 'model_sha256': sha,
                         'model_id': model.id, 'engine': model.engine} for p in outputs)
                except result_cache.CacheBusy:
                    raise
                except Exception as exc:
                    errors.append({'model_id': model.id, 'rule_id': rule['id'], 'engine': model.engine,
                                   'category_id': model.category_id, **failure(exc, text, rule_started),
                                   'coverage': 'incomplete'})
            if not getattr(model, 'active', True):
                continue
            started = monotonic()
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
        except result_cache.CacheBusy:
            raise
        except Exception as exc:
            errors.append(
                {
                    "model_id": model.id,
                    "engine": model.engine,
                    "category_id": model.category_id,
                    **failure(exc, text, started),
                    'coverage': 'incomplete',
                }
            )
    # Independent methods retain separate evidence; never average their scores.
    return predictions, errors
