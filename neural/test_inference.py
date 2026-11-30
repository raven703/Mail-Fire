"""Real local RuBERT/SetFit loading and existing MICE artifact API, no downloads."""
import hashlib
import json
import os
from pathlib import Path
import socket
import tempfile

import numpy as np
import torch


def deny_network(*args, **kwargs):
    raise AssertionError('Inference attempted network access')


def main():
    socket.create_connection = deny_network
    socket.socket.connect = deny_network
    socket.getaddrinfo = deny_network
    torch.manual_seed(50)
    torch.set_num_threads(2)
    from transformers import AutoModel, AutoModelForSequenceClassification, AutoTokenizer
    from sentence_transformers import SentenceTransformer
    from setfit import SetFitModel
    from sklearn.linear_model import LogisticRegression
    from app.ml_engines import _bundle, _scores, infer_binary

    base = Path('/models/rubert')
    hashes = {str(p.relative_to(base)): hashlib.sha256(p.read_bytes()).hexdigest()
              for p in base.rglob('*') if p.is_file() and '.cache' not in p.parts}
    texts = ['Передаю пароль доступа к серверу', 'План обычной встречи на завтра']
    tokenizer = AutoTokenizer.from_pretrained(base, local_files_only=True)
    model = AutoModel.from_pretrained(base, local_files_only=True).eval()
    encoded = tokenizer(texts, padding=True, return_tensors='pt')
    with torch.inference_mode():
        hidden = model(**encoded).last_hidden_state
    assert hidden.shape[0] == 2 and torch.isfinite(hidden).all()
    sentence = SentenceTransformer(str(base), device='cpu', local_files_only=True)
    vectors = sentence.encode(texts)
    assert vectors.shape == (2, 312) and np.isfinite(vectors).all()
    # The available checkpoint is an encoder, not a trained binary category head.
    # Deterministic temporary heads exercise serialization + the actual MICE API;
    # no production model or checkpoint is overwritten and no quality claim made.
    classifier = AutoModelForSequenceClassification.from_pretrained(base, num_labels=2, local_files_only=True)
    classifier.eval()
    rubert_scores = _scores('rubert', classifier, texts, tokenizer)
    with tempfile.TemporaryDirectory() as directory:
        classifier.save_pretrained(directory)
        tokenizer.save_pretrained(directory)
        artifact = _bundle(Path(directory), 'rubert', 'SECRET')
        rubert = infer_binary(artifact, texts[0], 'SECRET', .5)
    head = LogisticRegression(random_state=50).fit(vectors, [1, 0])
    setfit = SetFitModel(model_body=sentence, model_head=head)
    setfit_scores = _scores('setfit', setfit, texts)
    with tempfile.TemporaryDirectory() as directory:
        setfit.save_pretrained(directory)
        artifact = _bundle(Path(directory), 'setfit', 'SECRET')
        setfit_result = infer_binary(artifact, texts[0], 'SECRET', .5)
    for result in (rubert, setfit_result):
        assert result['category'] == 'SECRET' and 0 <= result['confidence'] <= 1
        assert {'matched', 'uncertain', 'threshold'} <= result.keys()
    gpu = {'available': torch.cuda.is_available(), 'count': torch.cuda.device_count()}
    if gpu['available']:
        with torch.inference_mode():
            output = model.to('cuda')(**{k: v.to('cuda') for k, v in encoded.items()}).last_hidden_state.cpu()
        assert torch.allclose(hidden, output, atol=1e-4, rtol=1e-4)
        gpu['inference'] = 'passed'
    else:
        gpu['inference'] = 'SKIPPED: no accessible CUDA device'
    assert os.getuid() == 10001
    print(json.dumps({'model_hashes': hashes, 'torch': torch.__version__, 'cuda': torch.version.cuda,
                      'hidden_shape': list(hidden.shape), 'embedding_shape': list(vectors.shape),
                      'embedding_sample': vectors[0, :8].tolist(), 'rubert_scores': rubert_scores.tolist(),
                      'setfit_scores': setfit_scores.tolist(), 'rubert_api': rubert,
                      'setfit_api': setfit_result, 'gpu': gpu, 'offline': True}))


if __name__ == '__main__':
    main()