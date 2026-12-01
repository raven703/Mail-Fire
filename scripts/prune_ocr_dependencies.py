"""Remove only obsolete OCR distributions, preserving shared RECORD files."""
from importlib.metadata import distributions
from pathlib import Path
import re


def canonical(name):
    return re.sub(r"[-_.]+", "-", name).lower()


root = Path('/app/.venv')
keep = set()
for filename in ('requirements.parser.lock', 'requirements.ocr.lock'):
    keep.update(canonical(line.split('==')[0]) for line in Path('/tmp', filename).read_text().splitlines()
                if '==' in line and not line.startswith('#'))
# RapidOCR's existing ONNX runtime is deliberately unchanged.
keep.update(('onnxruntime', 'flatbuffers', 'protobuf', 'sympy', 'mpmath', 'packaging', 'coloredlogs', 'humanfriendly'))
# The accepted seed has overlapping OpenCV wheels. Its active cv2 binary may
# link libraries recorded by another OpenCV wheel; preserve the complete existing
# OpenCV installation rather than replacing RapidOCR's numerical dependency.
keep.update(('opencv-python', 'opencv-contrib-python', 'opencv-python-headless'))
installed = list(distributions())
protected = {str(dist.locate_file(file).resolve()) for dist in installed
             if canonical(dist.metadata['Name']) in keep for file in dist.files or []}
for dist in installed:
    if canonical(dist.metadata['Name']) in keep:
        continue
    for file in dist.files or []:
        path = Path(dist.locate_file(file)).resolve()
        if path.is_relative_to(root) and str(path) not in protected and path.is_file():
            path.unlink()
# Remove empty package directories as well as RECORD files.
for path in sorted(root.rglob('*'), key=lambda p: len(p.parts), reverse=True):
    if path.is_dir() and not path.is_symlink():
        try:
            path.rmdir()
        except OSError:
            pass