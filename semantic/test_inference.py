"""Real cached MiniLM via the existing MICE vectors() API, offline."""
import hashlib
import json
import os
from pathlib import Path
import socket

import django
import numpy as np


def deny_network(*args, **kwargs):
    raise AssertionError('Embedding attempted network access')


def main():
    os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'mice.settings')
    django.setup()
    socket.create_connection = deny_network
    socket.socket.connect = deny_network
    socket.getaddrinfo = deny_network
    from records.semantic import MODEL, chunks, encoder, vectors
    texts = ['Передаю конфиденциальный документ', 'Передаю конфиденциальный документ',
             'The weather is sunny today']
    result = np.asarray(vectors(texts))
    assert result.shape == (3, 384) and np.isfinite(result).all()
    assert np.allclose(result[0], result[1]) and not np.allclose(result[0], result[2])
    assert chunks('one two three') == ['one two three']
    assert encoder() is encoder()
    models = Path(os.environ['EMBEDDING_CACHE_DIR'])
    hashes = {str(p.relative_to(models)): hashlib.sha256(p.read_bytes()).hexdigest()
              for p in models.rglob('*') if p.is_file() and '.locks' not in p.parts}
    import onnxruntime as ort
    assert os.getuid() == 10001
    print(json.dumps({'model': MODEL, 'shape': list(result.shape), 'vectors': result.tolist(),
                      'model_hashes': hashes, 'providers': ort.get_available_providers(),
                      'gpu': 'SKIPPED: retained onnxruntime CPU distribution', 'offline': True}))


if __name__ == '__main__':
    main()