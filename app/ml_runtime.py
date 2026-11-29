"""Predict with active global TF-IDF and independent per-category classifiers."""


def infer_models(active, text, *, rules=(), subject=""):
    import hashlib

    from app.ml import infer
    from app.ml_engines import infer_binary

    predictions, errors = [], []
    for model in active:
        try:
            sha = hashlib.sha256(bytes(model.artifact)).hexdigest()
            for rule in rules:
                config = rule['config']
                if rule['kind'] != 'ml' or config.get('model_sha256') != sha:
                    continue
                try:
                    if model.engine == 'tfidf':
                        if 'context' in config:
                            raise ValueError('TF-IDF does not support BERT fragmentation')
                        outputs = infer(model.artifact, text)
                        cutoff = float(config.get('min_confidence', .7))
                        outputs = [{**p, 'threshold': cutoff, 'matched': p['confidence'] >= cutoff} for p in outputs]
                    else:
                        outputs = [infer_binary(model.artifact, text, model.category_id,
                            float(config.get('min_confidence', .7)), options=config.get('context'), subject=subject)]
                    predictions.extend({**p, 'rule_id': rule['id'], 'model_sha256': sha,
                        'model_id': model.id, 'engine': model.engine} for p in outputs)
                except Exception as exc:
                    errors.append({'model_id': model.id, 'rule_id': rule['id'], 'engine': model.engine,
                                   'category_id': model.category_id, 'error': type(exc).__name__})
            if not getattr(model, 'active', True):
                continue
            if model.engine == "tfidf":
                if model.category_id is not None:
                    raise ValueError("TF-IDF model must be global")
                for prediction in infer(model.artifact, text):
                    predictions.append(
                        {
                            **prediction,
                            "model_id": model.id,
                            "engine": "tfidf",
                            'model_sha256': sha,
                        }
                    )
            elif model.engine in {"setfit", "rubert"} and model.category_id:
                category = model.category_id
                threshold = float(model.metrics["threshold"])
                prediction = infer_binary(model.artifact, text, category, threshold)
                predictions.append({**prediction, "model_id": model.id, "engine": model.engine, 'model_sha256': sha})
            else:
                raise ValueError("Invalid ML model metadata")
        except Exception as exc:
            errors.append(
                {
                    "model_id": model.id,
                    "engine": model.engine,
                    "category_id": model.category_id,
                    "error": type(exc).__name__,
                }
            )
    # Independent methods retain separate evidence; never average their scores.
    return predictions, errors
