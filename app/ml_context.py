"""Single-scale BERT inference. No Trainer dependency or decode/retokenize windows.

Fragmentation matches multiscale-context v3: specials and subject consume the
context budget; paragraph cuts are retokenized from the original text.
"""
import math
import re

SIZES = (128, 256, 512, 768, 1024, 1536, 2048)


def validate(options):
    defaults = dict(text_mode="whole", context_size=512, overlap=.5,
                    include_subject=False, aggregation="max", semantics="context-v3")
    if not isinstance(options, dict) or set(options) - set(defaults):
        raise ValueError("Unknown ML context options")
    values = defaults | options
    if values['text_mode'] not in {'whole', 'paragraph', 'windows'}:
        raise ValueError('Unknown ML text mode')
    if type(values['context_size']) is not int or values['context_size'] not in SIZES:
        raise ValueError('Unsupported context size')
    if type(values['overlap']) not in (float, int) or not 0 <= values['overlap'] < 1:
        raise ValueError('Overlap must be in [0, 1)')
    if type(values['include_subject']) is not bool or values['aggregation'] not in {'max', 'top2_mean'}:
        raise ValueError('Invalid ML aggregation/subject')
    if values['semantics'] not in {'context-v3', 'body-windows-b1000-v1'}:
        raise ValueError('Unknown ML fragment semantics')
    if values['semantics'] == 'body-windows-b1000-v1' and (
            values['text_mode'] != 'windows' or values['context_size'] != 128 or values['overlap'] != .5):
        raise ValueError('B1000 compatibility requires 128 body tokens and 50% overlap')
    return values


def spans(count, budget, overlap=.5):
    if budget < 1:
        raise ValueError('Subject leaves no body token budget')
    if not count:
        return [(0, 0)]
    result = []
    for start in range(0, count, max(1, int(budget * (1 - overlap)))):
        result.append((start, min(count, start + budget)))
        if start + budget >= count:
            break
    return result


def aggregate(values, mode):
    values = sorted(values, reverse=True)
    if not values or any(not math.isfinite(v) or not 0 <= v <= 1 for v in values):
        raise ValueError('Invalid fragment scores')
    return values[0] if mode == 'max' else sum(values[:2]) / min(2, len(values))


def fragments(tokenizer, text, subject, options, limit):
    options = validate(options)
    if options['semantics'] == 'body-windows-b1000-v1':
        return historical_fragments(tokenizer, text, subject, options, limit)
    size = options['context_size']
    if size > limit:
        raise ValueError(f'Context {size} exceeds model capacity {limit}')
    if tokenizer.num_special_tokens_to_add(False) != 2:
        raise ValueError('Only audited BERT single-sequence layout is supported')
    def special(ids):
        expected = [tokenizer.cls_token_id] + list(ids) + [tokenizer.sep_token_id]
        probe = tokenizer('проверка', add_special_tokens=False, truncation=False)['input_ids']
        if tokenizer('проверка', add_special_tokens=True, truncation=False)['input_ids'] != [tokenizer.cls_token_id] + probe + [tokenizer.sep_token_id]:
            raise ValueError('Unexpected special token layout')
        return expected
    leading = len(text) - len(text.lstrip())
    body = text.strip()
    prefix = subject.strip() + '\n' if options['include_subject'] else ''
    prefix_ids = tokenizer(prefix, add_special_tokens=False, truncation=False)['input_ids'] if prefix else []
    encoded = tokenizer(body, add_special_tokens=False, truncation=False, return_offsets_mapping=True)
    ids, offsets = encoded['input_ids'], encoded['offset_mapping']
    budget = size - 2 - len(prefix_ids)
    if budget < 1:
        raise ValueError('Subject leaves no body token budget')
    result = []
    def append(sequence, a, b):
        if len(sequence) > size:
            raise ValueError('Retokenized paragraph exceeds context')
        result.append(dict(input_ids=sequence, start=a+leading, end=b+leading,
                           excerpt=body[a:b]))
    if options['text_mode'] == 'paragraph':
        safe_budget = budget - 2
        if safe_budget < 8:
            raise ValueError('Paragraph subject exceeds safe budget')
        for match in re.finditer(r'\S(?:.*?\S)?(?=\n\s*\n|$)', body, re.S):
            a, b = match.span()
            sequence = tokenizer(prefix + body[a:b], add_special_tokens=True, truncation=False)['input_ids']
            cuts = [(a, b)]
            if len(sequence) > size:
                local = tokenizer(body[a:b], add_special_tokens=False, truncation=False,
                                  return_offsets_mapping=True)['offset_mapping']
                cuts = [(a+local[x][0], a+local[y-1][1])
                        for x, y in spans(len(local), safe_budget, options['overlap'])]
            for x, y in cuts:
                append(tokenizer(prefix+body[x:y], add_special_tokens=True, truncation=False)['input_ids'], x, y)
    else:
        ranges = [(0, min(len(ids), budget))] if options['text_mode'] == 'whole' else spans(len(ids), budget, options['overlap'])
        for a, b in ranges:
            append(special(prefix_ids + ids[a:b]), offsets[a][0] if a < len(offsets) else 0,
                   offsets[b-1][1] if b else 0)
    if not result:
        append(special(prefix_ids), 0, 0)
    return result


def historical_fragments(tokenizer, text, subject, options, limit):
    """Frozen B1000 source_spans/bounded contract, not a 128 total-token budget.

    Slice 128 body tokens, stride 64; retokenize original character slices with
    subject. Only oversized sequences are subdivided to the 512-token limit.
    """
    if limit < 512:
        raise ValueError('B1000 semantics require a 512-token model')
    leading = len(text) - len(text.lstrip())
    body = text.strip()
    prefix = subject.strip() + '\n' if options['include_subject'] else ''
    offsets = tokenizer(body, add_special_tokens=False, truncation=False,
                        return_offsets_mapping=True)['offset_mapping']
    budget = 512 - len(tokenizer(prefix, add_special_tokens=False, truncation=False)['input_ids']) - tokenizer.num_special_tokens_to_add(False) - 2
    if budget < 8:
        raise ValueError('Subject exceeds safe B1000 fragment budget')
    result = []
    for a, b in spans(len(offsets), 128, .5):
        if not offsets:
            continue
        start, end = offsets[a][0], offsets[b-1][1]
        sequence = tokenizer(prefix+body[start:end], add_special_tokens=True, truncation=False)['input_ids']
        cuts = [(start, end)]
        if len(sequence) > 512:
            local = tokenizer(body[start:end], add_special_tokens=False, truncation=False,
                              return_offsets_mapping=True)['offset_mapping']
            cuts = [(start+local[x][0], start+local[y-1][1]) for x, y in spans(len(local), budget, .5)]
        for x, y in cuts:
            sequence = tokenizer(prefix+body[x:y], add_special_tokens=True, truncation=False)['input_ids']
            if len(sequence) > 512:
                raise ValueError('B1000 retokenized fragment exceeds model limit')
            result.append(dict(input_ids=sequence, start=x+leading, end=y+leading, excerpt=body[x:y]))
    if not result:
        raise ValueError('B1000 semantics require non-empty body')
    return result


def predict(model, tokenizer, engine, text, subject, options):
    import torch
    if validate(options)['semantics'] == 'body-windows-b1000-v1' and engine != 'rubert':
        raise ValueError('B1000 compatibility is audited for RuBERT only')
    body = model.model_body if engine == 'setfit' else model
    tokenizer = body.tokenizer if engine == 'setfit' else tokenizer
    transformer = body[0].auto_model if engine == 'setfit' else body
    # Check actual positional table as well as config/tokenizer metadata.
    embeddings = transformer.embeddings if engine == 'setfit' else transformer.bert.embeddings
    limit = min(int(transformer.config.max_position_embeddings),
                embeddings.position_embeddings.num_embeddings, int(tokenizer.model_max_length))
    chunks = fragments(tokenizer, text, subject, options, limit)
    body.eval()
    device = next(body.parameters()).device
    for chunk in chunks:
        tokens = tokenizer.pad({'input_ids': [chunk['input_ids']]}, padding=True, return_tensors='pt')
        tokens = {k: v.to(device) for k, v in tokens.items()}
        with torch.inference_mode():
            if engine == 'setfit':
                embedding = body(tokens)['sentence_embedding'].cpu().numpy()
                value = float(model.model_head.predict_proba(embedding)[0, 1])
            else:
                value = float(torch.softmax(body(**tokens).logits, dim=-1)[0, 1].cpu())
        chunk['score'] = value
        chunk['tokens'] = len(chunk.pop('input_ids'))
    return aggregate([c['score'] for c in chunks], validate(options)['aggregation']), chunks, limit