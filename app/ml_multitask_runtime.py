"""Strict local multi-task artifact validation and bounded Trainer inference."""
import json
import math
from pathlib import Path

from app.ml_message_windows import processing_options


def validate_metadata(manifest, config):
    from app.semantic_text import compatible
    compatible(manifest.get('text_preparation_version'))
    compatible(config.get('mice_text_preparation_version'))
    if manifest.get('text_preparation_version') != config.get('mice_text_preparation_version'):
        raise ValueError('Incompatible text preparation metadata')
    category = manifest.get('category')
    meta = config.get('mice_multitask', {})
    processing = config.get('mice_text_processing', {})
    if not isinstance(meta, dict) or not isinstance(processing, dict):
        raise ValueError('Invalid multi-task metadata objects')
    if (manifest.get('engine') != 'rubert-multitask' or manifest.get('format') != 1
            or not isinstance(category, str) or not category
            or config.get('model_type') != 'bert'
            or meta.get('version') != 1 or meta.get('category') != category
            or meta.get('bio_labels') != ['O', 'B-THREAT', 'I-THREAT']
            or meta.get('sequence_labels') != ['SAFE', 'THREAT']
            or meta.get('offsets') != 'python_unicode_start_inclusive_end_exclusive'
            or meta.get('token_overlap_aggregation') != 'mean_logits'):
        raise ValueError('Incompatible multi-task schema/category/labels/offsets')
    threshold = meta.get('threshold')
    if type(threshold) not in (int, float) or not math.isfinite(threshold) or not 0 <= threshold <= 1:
        raise ValueError('Invalid multi-task threshold')
    if (processing != processing_options(processing) or processing.get('mode') != 'windows'
            or manifest.get('text_processing') != processing
            or not 3 <= processing['max_length'] <= 512
            or type(config.get('max_position_embeddings')) is not int
            or processing['max_length'] > config['max_position_embeddings']):
        raise ValueError('Incompatible multi-task processing metadata')
    return meta


def load(path, manifest):
    from safetensors.torch import load_file
    from transformers import AutoTokenizer, BertConfig
    from app.ml_multitask_model import MultiTaskRuBERT

    path = Path(path)
    config = json.loads((path / 'config.json').read_text())
    validate_metadata(manifest, config)
    # Bound architecture before allocating a model from untrusted JSON.
    bounds = {'hidden_size': 1024, 'intermediate_size': 4096, 'vocab_size': 150000,
              'num_hidden_layers': 12, 'num_attention_heads': 32, 'max_position_embeddings': 4096}
    if any(type(config.get(k)) is not int or not 1 <= config[k] <= v for k, v in bounds.items()):
        raise ValueError('Multi-task architecture exceeds resource limits')
    tokenizer = AutoTokenizer.from_pretrained(str(path), local_files_only=True,
                                             trust_remote_code=False, use_fast=True)
    if not tokenizer.is_fast or tokenizer.num_special_tokens_to_add(pair=False) != 2:
        raise ValueError('Multi-task requires a fast BERT tokenizer')
    if len(tokenizer) > config['vocab_size'] or any(type(value) is not int or not 0 <= value < config['vocab_size']
            for value in (tokenizer.cls_token_id, tokenizer.sep_token_id, tokenizer.pad_token_id)):
        raise ValueError('Tokenizer vocabulary mismatch')
    if config['mice_text_processing']['max_length'] > tokenizer.model_max_length:
        raise ValueError('Tokenizer capacity mismatch')
    model = MultiTaskRuBERT(BertConfig.from_dict(config))
    weights = load_file(str(path / 'model.safetensors'), device='cpu')
    # strict=True rejects missing encoder/pooler and either head, extra keys and shapes.
    model.load_state_dict(weights, strict=True)
    del weights
    model.eval()
    return model, tokenizer


def infer(model, tokenizer, text, category, threshold, options=None, *, sample_limit=None, priority_spans=()):
    from app.ml_multitask_model import predict_rows
    if options is not None:
        raise ValueError('Multi-task processing is fixed by artifact metadata')
    if type(threshold) not in (int, float) or not math.isfinite(threshold) or not 0 <= threshold <= 1:
        raise ValueError('Invalid inference threshold')
    # Fail explicitly, never silently truncate or report a partial negative.
    if len(text) > 250000:
        from app.inference_diagnostics import InferenceLimit
        raise InferenceLimit("document_limit", input_chars=len(text), char_limit=250000)
    scores, _, encodings, spans = predict_rows(model, tokenizer, [{'text': text}], max_windows=256,
                                                  **({"sample_limit": sample_limit, "priority_spans": priority_spans} if sample_limit else {}))
    total = len(encodings[0]['windows'])
    selected = encodings[0].get('windows_selected', total)
    sampled = selected < total
    score = float(scores[0])
    if not math.isfinite(score):
        raise ValueError('Nonfinite multi-task score')
    return {'category': category, 'confidence': score, 'threshold': threshold,
            'matched': True if score >= threshold else None if sampled else False,
            'uncertain': sampled or abs(score - threshold) < .1,
            'threat_spans': spans[0], 'coverage': 'sampled' if sampled else 'complete',
            'windows_total': total, 'windows_selected': selected,
            'inference_diagnostics': {'input_chars': len(text), 'token_count': len(encodings[0]['offsets']),
                'windows_total': total, 'windows_selected': selected, 'window_limit': 256,
                'max_window_tokens': model.config.mice_text_processing['max_length']},
            'offsets': 'python_unicode_start_inclusive_end_exclusive'}