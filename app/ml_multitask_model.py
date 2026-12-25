"""Optional neural implementation. Imported only by the multi-task CLI/runtime."""
import numpy as np
import torch
from transformers import BertModel, BertPreTrainedModel

from app.ml_message_windows import message_logits
from app.ml_multitask import BIO, IGNORE, decode_spans, encode_row


class MultiTaskRuBERT(BertPreTrainedModel):
    def __init__(self, config):
        super().__init__(config)
        self.bert = BertModel(config)
        self.dropout = torch.nn.Dropout(config.hidden_dropout_prob)
        self.sequence_classifier = torch.nn.Linear(config.hidden_size, 2)
        self.token_classifier = torch.nn.Linear(config.hidden_size, len(BIO))
        self.post_init()

    def forward(self, input_ids, attention_mask=None, token_type_ids=None):
        encoded = self.bert(input_ids=input_ids, attention_mask=attention_mask,
                            token_type_ids=token_type_ids, return_dict=True)
        return {"logits": self.sequence_classifier(self.dropout(encoded.pooler_output)),
                "token_logits": self.token_classifier(self.dropout(encoded.last_hidden_state))}



def predict_rows(model, tokenizer, rows, *, max_windows=None, sample_limit=None, priority_spans=()):
    """Mean token logits over overlapping contexts, max sequence probability."""
    model.eval()
    device = next(model.parameters()).device
    scores, predictions, encodings, fragments = [], [], [], []
    options = model.config.mice_text_processing
    for row in rows:
        encoded = encode_row(tokenizer, row, options, model.config.max_position_embeddings)
        from app.attachment_sampling import token_windows
        from app.inference_diagnostics import InferenceLimit
        selected = token_windows(encoded, sample_limit, priority_spans)
        if max_windows is not None and len(selected) > max_windows:
            raise InferenceLimit("window_limit", input_chars=len(row["text"]),
                token_count=len(encoded["offsets"]), windows_total=len(encoded["windows"]),
                windows_selected=len(selected), window_limit=max_windows,
                max_window_tokens=options["max_length"])
        if sample_limit:
            encoded["windows_selected"] = len(selected)
        totals = np.zeros((len(encoded["offsets"]), len(BIO)), dtype=np.float64)
        counts = np.zeros(len(totals), dtype=int)
        best = 0.0
        for window_index in selected:
            window = encoded["windows"][window_index]
            tokens = tokenizer.pad([{k: window[k] for k in ("input_ids", "attention_mask")}],
                                   padding=True, return_tensors="pt")
            with torch.inference_mode():
                output = model(**{k: v.to(device) for k, v in tokens.items()})
            if not all(torch.isfinite(output[key]).all() for key in ('logits', 'token_logits')):
                raise ValueError('Nonfinite multi-task logits')
            best = max(best, float(output["logits"].float().softmax(-1)[0, 1].cpu()))
            values = output["token_logits"][0].float().cpu().numpy()
            for position, index in enumerate(window["token_indices"]):
                if index >= 0:
                    totals[index] += values[position]
                    counts[index] += 1
        if len(selected) == len(encoded["windows"]) and len(counts) and not (counts > 0).all():
            raise RuntimeError("Incomplete token window coverage")
        predicted = (totals / np.maximum(counts[:, None], 1)).argmax(-1).tolist()
        scores.append(best)
        predictions.append(predicted)
        encodings.append(encoded)
        fragments.append(decode_spans(row["text"], encoded["offsets"], predicted))
    return np.asarray(scores), predictions, encodings, fragments
