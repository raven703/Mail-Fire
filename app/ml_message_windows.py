"""Message bags for local BERT models; no neural imports at CLI startup."""


def processing_options(options):
    length = options.get("max_length", 512)
    overlap = options.get("window_overlap")
    if type(length) is not int or length < 3:
        raise ValueError("max_length must be an integer >= 3")
    if overlap is not None and (type(overlap) is not int or not 0 <= overlap < length - 2):
        raise ValueError("window_overlap must be null or a token count below max_length - 2")
    return {"version": 1, "mode": "truncate" if overlap is None else "windows",
            "max_length": length, "window_overlap": overlap, "aggregation": "max",
            "supervision": "message"}


def model_processing(model):
    value = getattr(getattr(model, "config", None), "mice_text_processing", None)
    if value is None:
        return None
    expected = processing_options(value)
    if value != expected:
        raise ValueError("Unsupported model text processing metadata")
    return expected


def encode_message(tokenizer, text, processing, limit):
    size = processing["max_length"]
    if size > limit or size > tokenizer.model_max_length:
        raise ValueError("max_length exceeds model/tokenizer capacity")
    if processing["mode"] == "truncate":
        return [dict(tokenizer(text, truncation=True, max_length=size, padding=False))]
    ids = tokenizer(text, add_special_tokens=False, truncation=False)["input_ids"]
    budget = size - tokenizer.num_special_tokens_to_add(pair=False)
    if tokenizer.num_special_tokens_to_add(pair=False) != 2:
        raise ValueError("Only BERT single-sequence special tokens are supported")
    overlap = processing["window_overlap"]
    if budget <= overlap:
        raise ValueError("window_overlap leaves no token stride")
    result = []
    for start in range(0, max(1, len(ids)), budget - overlap):
        sequence = [tokenizer.cls_token_id, *ids[start:start + budget], tokenizer.sep_token_id]
        result.append({"input_ids": sequence, "attention_mask": [1] * len(sequence)})
        if start + budget >= len(ids):
            break
    return result


def message_logits(window_logits, message_index, count):
    """Max positive probability == max binary logit margin; one loss per bag.

    Gradients flow through the strongest window, not through fabricated window
    labels. This also suppresses the strongest false alarm in negative bags.
    """
    import torch

    margins = window_logits.float()[:, 1] - window_logits.float()[:, 0]
    maxima = torch.stack([margins[message_index == i].max() for i in range(count)])
    return torch.stack([torch.zeros_like(maxima), maxima], dim=1)


class MessageCollator:
    def __init__(self, tokenizer):
        self.tokenizer = tokenizer

    def __call__(self, examples):
        import torch

        windows, owners = [], []
        for index, example in enumerate(examples):
            windows.extend(example["windows"])
            owners.extend([index] * len(example["windows"]))
        # Labels first: Transformers must detect message batch size, not windows.
        return {"labels": torch.tensor([e["labels"] for e in examples], dtype=torch.long),
                "message_index": torch.tensor(owners, dtype=torch.long),
                **self.tokenizer.pad(windows, padding=True, return_tensors="pt")}


def message_loss(model, inputs, positive_weight=1.0):
    import torch

    tokens = {k: v for k, v in inputs.items() if k not in {"labels", "message_index"}}
    logits = message_logits(model(**tokens).logits, inputs["message_index"], len(inputs["labels"]))
    loss = torch.nn.functional.cross_entropy(
        logits, inputs["labels"], weight=logits.new_tensor([1.0, positive_weight]))
    return loss, {"logits": logits}


def score_messages(model, tokenizer, texts, processing):
    import numpy as np
    import torch

    model.eval()
    device = next(model.parameters()).device
    scores = []
    for text in texts:
        windows = encode_message(tokenizer, text, processing, model.config.max_position_embeddings)
        best = 0.0
        for start in range(0, len(windows), 8):
            tokens = tokenizer.pad(windows[start:start + 8], padding=True, return_tensors="pt")
            with torch.inference_mode():
                logits = model(**{k: v.to(device) for k, v in tokens.items()}).logits
                best = max(best, float(torch.softmax(logits.float(), dim=-1)[:, 1].max().cpu()))
        scores.append(best)
    return np.asarray(scores)
