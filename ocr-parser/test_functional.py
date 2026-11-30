"""Offline HTTP OCR checks using the same synthetic image for both providers."""
import base64
import hashlib
import io
import json
import os
from pathlib import Path
import urllib.request


def call(data, name, provider=None, operation='extract', force=False):
    payload = json.dumps(dict(operation=operation, data=base64.b64encode(data).decode(),
                              name=name, provider=provider, force_ocr=force)).encode()
    with urllib.request.urlopen('http://127.0.0.1:8090/parse', payload, timeout=180) as response:
        return json.load(response)


def main():
    from PIL import Image, ImageDraw, ImageFont
    import pymupdf
    import importlib.metadata as metadata
    assert os.getuid() == 10001
    status = Path('/proc/self/status').read_text()
    assert 'CapEff:\t0000000000000000' in status and 'NoNewPrivs:\t1' in status
    assert not os.access('/app', os.W_OK)
    probe = call(b'', '', operation='probe')
    assert probe['network_denied'] and probe['database_secret'] is None
    assert not any(probe['sensitive_paths'].values())
    image = Image.new('RGB', (1200, 250), 'white')
    draw = ImageDraw.Draw(image)
    font = ImageFont.truetype('/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf', 42)
    draw.text((30, 30), 'MICE OCR TEST 12345', font=font, fill='black')
    draw.text((30, 110), 'Проверка документа 67890', font=font, fill='black')
    stream = io.BytesIO()
    image.save(stream, format='PNG')
    png = stream.getvalue()
    document = pymupdf.open()
    document.new_page(width=1200, height=250).insert_image(pymupdf.Rect(0, 0, 1200, 250), stream=png)
    pdf = document.tobytes()
    document.close()
    results = []
    for provider in ('rapidocr', 'paddleocr'):
        with urllib.request.urlopen('http://127.0.0.1:8090/health?provider=' + provider) as response:
            assert response.status == 200
        for name, data, force in [('image.png', png, False), ('scan.pdf', pdf, False), ('forced.pdf', pdf, True)]:
            result = call(data, name, provider, force=force)
            assert result['status'] == 'ANALYZED', (provider, name, result)
            assert '12345' in result['text'] and 'документа' in result['text'].lower(), (provider, name, result)
            records = result['details'].get('ocr', [])
            assert records and records[0]['backend'] == provider and records[0]['blocks']
            results.append({'provider': provider, 'name': name, 'text': result['text'], 'passed': True})
    models = {}
    for root in (Path('/opt/ocr-models'), Path('/app/.venv/lib/python3.12/site-packages/rapidocr/models')):
        for path in sorted(root.rglob('*')):
            if path.is_file():
                models[str(path)] = hashlib.sha256(path.read_bytes()).hexdigest()
    print(json.dumps({'ocr': results, 'isolation': probe, 'models': models,
                      'python_distributions': {d.metadata['Name']: d.version for d in metadata.distributions()}}, ensure_ascii=False))


if __name__ == '__main__':
    main()